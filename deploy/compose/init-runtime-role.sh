#!/bin/sh
set -eu

: "${ANVIL_POSTGRES_RUNTIME_PASSWORD:?Set ANVIL_POSTGRES_RUNTIME_PASSWORD}"

psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  --set=runtime_password="$ANVIL_POSTGRES_RUNTIME_PASSWORD" <<'SQL'
SELECT format(
    'CREATE ROLE anvil_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD %L',
    :'runtime_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anvil_runtime')
\gexec
ALTER ROLE anvil_runtime
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS
    PASSWORD :'runtime_password';
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_auth_members
        WHERE member = (SELECT oid FROM pg_roles WHERE rolname = 'anvil_runtime')
    ) THEN
        RAISE EXCEPTION 'anvil_runtime must not be a member of another role';
    END IF;
END
$$;
GRANT USAGE ON SCHEMA public TO anvil_runtime;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM anvil_runtime;
SELECT format(
    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %I.%I TO anvil_runtime',
    schemaname, tablename
)
FROM pg_tables
WHERE schemaname = 'public' AND tablename <> 'schema_migrations'
\gexec
-- Readiness reads the applied migrations; the runtime role never writes them.
GRANT SELECT ON TABLE schema_migrations TO anvil_runtime;
SQL
