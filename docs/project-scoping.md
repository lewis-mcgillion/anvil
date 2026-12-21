# Project-scoped storage

All project-owned SQL in `server/anvil_server` runs inside
`project_connection(engine, project_id)` (`server/anvil_server/database.py`).
It requires a `uuid.UUID` and raises `ValueError` before a connection is
taken, so a missing or malformed scope fails before any query is sent. It
opens a transaction with `engine.begin()` and runs
`SELECT set_config('anvil.project_id', :project_id, true)`; the `true` makes
the setting transaction-local (`SET LOCAL` semantics), so it is cleared by
both commit and rollback before the pooled connection is reused. An exception
raised in the block, including asyncio cancellation, rolls the transaction
back. Helpers that take an open connection (`quota.py`, `audit.py`) are only
called from inside one.

Repository methods (`server/anvil_server/repositories.py`, and the query code
in `routes.py`, `events.py`, `capture.py`, `jobs.py`, `worker.py` and the
other modules) take `project_id` as an explicit argument and also include
`project_id = :project` in their lookup and mutation predicates. The project
comes from the `/v1/projects/{project_id}/...` path or the `project_id` query
parameter; `security.authorize` resolves the caller's scopes for that project
(API key in `api_keys`, or OIDC subject via `project_grants`) through the same
helper. A lookup, update or delete that matches no row in the scoped project
returns `None` or `False`, and routes report it as `404 not_found`; callers
must not infer whether a different project owns the identifier.

The worker (`server/anvil_server/worker.py`) serves one project, read from
`ANVIL_WORKER_PROJECT_ID`, and uses `project_connection` for every query.

## Row-level security

Every table with a `project_id` column has RLS enabled and forced
(`ENABLE` and `FORCE ROW LEVEL SECURITY`) with a `<table>_project_isolation`
policy, `USING` and `WITH CHECK`
`project_id = nullif(current_setting('anvil.project_id', true), '')::uuid`
(`migrations/0001_core.sql` and later migrations). `projects` is scoped the
same way on its `id` (`migrations/0016_project_rls.sql`), plus a
`projects_creation` policy that lets an unscoped `INSERT` create a project.
`organizations`, `principals` and `schema_migrations` have no `project_id`
and no policy.

RLS only binds a role that is not a superuser and lacks `BYPASSRLS`. In
`deploy/compose` the API and worker connect as `anvil_runtime`, created by
`deploy/compose/init-runtime-role.sh` as `NOSUPERUSER NOBYPASSRLS`, with no
role memberships and DML-only grants; it does not own the tables. As that
role, SQL without a transaction-local project setting sees no projects and no
project-owned rows, changes neither, and cannot insert project-owned rows.
`tests/tenant-isolation.sql`
checks unscoped reads and updates, cross-project reads and that the setting
does not outlive the transaction; `test_runtime_role_enforces_unscoped_rls` in
`server/tests/test_postgres_integration.py` checks the role's attributes.
Migrations are applied as the owning role (`anvil` in `deploy/compose`), not
as `anvil_runtime`. `FORCE` subjects a non-superuser owner to the policies
too, which is why `migrations/0012_scrub_key_secrets.sql` lifts it for its data
fix.
