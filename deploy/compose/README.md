# Local-only Compose foundation

Set `ANVIL_POSTGRES_PASSWORD` and `ANVIL_POSTGRES_RUNTIME_PASSWORD` to
distinct, URL-safe strong values, and `ANVIL_CURSOR_SECRET` to another
distinct random value of at least 16 characters.
From `deploy/compose`, run `docker compose up --build`. API access is bound to
`127.0.0.1:8080`, and PostgreSQL is not published to the host.

This is **not yet** a complete Anvil installation. Compose runs PostgreSQL 18,
the same major version as CI. A database volume created by the earlier
`postgres:16` pin is not upgraded in place; dump and restore it first. On a new,
empty database, PostgreSQL initializes `anvil` as the migration owner. The API
and worker use `anvil_runtime`, a separate non-owner, non-superuser role with no
RLS bypass. Start PostgreSQL with `docker compose up -d postgres`, apply the SQL
migrations as `anvil`, then provision the runtime role and grants, stopping on
any failure. `python scripts/apply_migrations.py --check` fails if this list
drifts from the authoritative order in `docs/compatibility.md`:

```sh
for migration in 0001_core 0002_authorization 0002_jobs 0002_administration \
  0003_run_metadata 0004_seal_jobs 0005_agent_versions 0006_archive_jobs \
  0007_comparisons 0008_privacy_deletion 0008_attempt_evidence 0009_fault_reports \
  0010_background_jobs 0011_capture_quota 0012_scrub_key_secrets 0013_reexecutions \
  0014_suites 0015_artifact_run_scope 0016_project_rls \
  0017_open_capture_index 0018_retention_index 0019_spool_delivery 0020_hot_capture_bytes; do
  docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U anvil -d anvil \
    -f "/anvil-migrations/${migration}.sql" || exit 1
done
docker compose exec -T postgres /anvil-init-runtime-role.sh
docker compose up -d --build api
```

Start the dashboard with `docker compose up -d --build web` and open
`http://127.0.0.1:3000`. Its `/v1/` requests proxy to the private Compose API;
the dashboard does not embed API credentials. Both exposed ports bind only to
loopback. This is a local development deployment, not a public TLS endpoint.

The provisioning script is safe to rerun after every migration. It grants the
runtime role schema usage and table CRUD, except `schema_migrations`, which it
may only read so readiness can check the applied migrations; the
role receives no ownership, role memberships or DDL privileges. Provisioning
fails if the runtime role has been granted membership in another role. Do not
rerun migrations against an existing database without inspecting
`schema_migrations` and confirming the required upgrade path. The mounted
migration directory is read-only. The worker requires an explicitly
configured project ID (`ANVIL_WORKER_PROJECT_ID`) and is opt-in via
`docker compose --profile worker up --build`. An absent or invalid worker ID
causes the worker to fail closed at startup; it does not prevent starting the
default API/PostgreSQL profile. The worker does not perform
re-execution. The sandboxed replay runner/UI/offline demo do not
yet exist as supported Compose services. Do not expose this setup to the
internet or claim recorded re-execution isolation until ANVIL-037/073 are
completed. Stop with `docker compose down` to retain database volume; use
`docker compose down --volumes` only when intentionally destroying data.
