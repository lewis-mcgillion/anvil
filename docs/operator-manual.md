# Anvil operator and contributor preflight

## Contributor workflow

Use Python 3.12 with the pinned dependencies and work in a dedicated branch.
Run focused tests for each changed component before opening a PR. Keep replay
strictly offline: the fixture matcher must never execute original tools,
contact providers, or treat unavailable evidence as success. Review
`docs/architecture.md`, `docs/threat-model.md` and `docs/adr/` before changing
public contracts. Interface changes require schema and compatibility tests.

## Operator checklist

- Bind the API to loopback during development; public deployments require TLS,
  trusted OIDC claims and operator-controlled secrets. Never mount secrets or
  the Docker socket into a runner.
- Validate and apply PostgreSQL migrations in version order in a disposable
  instance before upgrading production. Create and verify a backup before
  schema changes. Preserve immutable recording evidence and hashes.
  `python scripts/apply_migrations.py` reads `schema_migrations` and applies
  only the missing migrations, in order; on a current schema it prints
  `nothing to apply`. It refuses, with one line and exit 1, a database that
  records a version the checkout does not know or that skips a migration.
  A migration that locks a table waits for the lock without limit, and new
  ingest queues behind it while it waits. Apply migrations that lock `runs`
  with ingest paused, or bound the wait with
  `PGOPTIONS='-c lock_timeout=5s' python scripts/apply_migrations.py`; see
  `docs/compatibility.md`, "Applying migrations that take strong locks".
- Use separate PostgreSQL roles. A migration-owner role owns the schema and
  applies migrations but is never used by the API or worker. Configure both
  services with a distinct `LOGIN NOSUPERUSER NOBYPASSRLS` runtime role that
  owns no tables and has only schema usage plus required table
  `SELECT`, `INSERT`, `UPDATE` and `DELETE` privileges. Reapply these grants
  after migrations. This ensures project RLS policies apply even when an
  application query omits its project predicate.
- Treat 429 as throttling: honor `Retry-After` and retry only safe/idempotent
  operations with the original idempotency key. Cancellation must fence the
  worker and leave a terminal, auditable outcome.
- On a suspected leak, disable external access, rotate affected API keys and
  provider profiles, preserve redacted audit evidence and restore service
  only after project-boundary validation.

## Recovery and upgrades

Restore PostgreSQL into an isolated environment first, replay the forward
migrations and compare recording archive hashes with the backed-up manifest.
For a disposable database restore, keep credentials outside command history
and use separate connection URLs supplied through environment files or a
secret manager. A typical logical-backup sequence is:

```sh
pg_dump --format=custom --no-owner --no-acl --file=anvil.backup "$ANVIL_SOURCE_DATABASE_URL"
createdb --maintenance-db="$ANVIL_ADMIN_DATABASE_URL" anvil_restore
pg_restore --exit-on-error --no-owner --no-acl --dbname="$ANVIL_RESTORE_DATABASE_URL" anvil.backup
```

These commands require a **new, empty, disposable** restore database with
matching PostgreSQL major version and installed extensions. Never point
`ANVIL_RESTORE_DATABASE_URL` at production. Do not automatically reapply
migrations already included in a logical backup: first inspect the restored
schema and migration history. Restore as the migration owner, then reapply
runtime grants before starting the API or worker. The `migrations/` directory contains several
`0002_*.sql` files; numeric prefixes alone do not establish a safe upgrade
order. Confirm the applied migration set and dependencies with the release
operator before running any SQL. `pg_restore` success alone does not prove
recording integrity, tenant isolation, RLS or suite replay correctness.
Before restoration, verify the target hostname and database name independently
against the disposable environment inventory; do not infer safety from a
variable named `ANVIL_RESTORE_DATABASE_URL`. The restore operator must verify
the target is empty and has no production application clients. Stop rather
than overwrite or use `--clean` when the database is populated.
`scripts/backup_restore_evidence.py` drops and recreates the database that
`ANVIL_RESTORE_DATABASE_URL` names, on the server `ANVIL_SOURCE_DATABASE_URL`
names. Unset or change that variable after a real restore before you run the
script from the same shell or environment file. The script refuses a restore
database that holds an organization or project other than its own evidence ids,
or that names another host or port than the source, but do not rely on the
refusal to protect restored data.
Verify project RLS and authorization before pointing an API at restored data.
Do not downgrade schema versions in place; use a verified backup/restore
procedure. Run recorded fixture tests and compare immutable projection hashes
before reopening any services. Full restoration and suite replay instructions
remain pending ANVIL-076 and ANVIL-058.

Current limitation: there is no supported production installation, verified
isolated runner or live broker. This document does not replace independent
restore validation or authorize a public deployment.
