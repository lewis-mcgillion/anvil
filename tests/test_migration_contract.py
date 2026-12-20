"""Contract checks for the first PostgreSQL migration."""

from pathlib import Path
import unittest


MIGRATION = Path(__file__).parents[1] / "migrations" / "0001_core.sql"
AUTH_MIGRATION = Path(__file__).parents[1] / "migrations" / "0002_authorization.sql"
ADMIN_MIGRATION = Path(__file__).parents[1] / "migrations" / "0002_administration.sql"


class CoreMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_transactional_and_versioned(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("CREATE TABLE schema_migrations", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0001_core')", self.sql)

    def test_core_entities_and_project_scope_are_present(self):
        for table in (
            "organizations",
            "projects",
            "principals",
            "project_grants",
            "runs",
            "run_streams",
            "events",
            "artifacts",
            "recordings",
        ):
            self.assertIn(f"CREATE TABLE {table}", self.sql)
        self.assertIn("project_id uuid NOT NULL", self.sql)
        self.assertIn("CREATE OR REPLACE FUNCTION is_uuidv7", self.sql)

    def test_event_conflicts_are_rejected_by_constraints(self):
        self.assertIn("event_id uuid PRIMARY KEY", self.sql)
        self.assertIn("UNIQUE (stream_id, sequence)", self.sql)
        self.assertIn("content_hash bytea NOT NULL", self.sql)
        self.assertIn("octet_length(content_hash) = 32", self.sql)
        self.assertIn("events_are_immutable", self.sql)

    def test_replay_data_has_no_execution_capability(self):
        self.assertNotIn("command", self.sql.lower())
        self.assertNotIn("production", self.sql.lower())
        self.assertIn("replay_safe boolean NOT NULL", self.sql)


class AuthorizationMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = AUTH_MIGRATION.read_text(encoding="utf-8")

    def test_api_keys_are_project_scoped_and_hashed(self):
        self.assertIn("bootstrap_principal", self.sql)
        self.assertIn("CREATE TABLE api_keys", self.sql)
        self.assertIn("key_hash bytea NOT NULL", self.sql)
        self.assertIn("octet_length(key_hash) = 32", self.sql)
        self.assertIn("UNIQUE (project_id, name)", self.sql)
        self.assertIn("rotated_from uuid", self.sql)
        self.assertIn("revoked_at timestamptz", self.sql)

    def test_scope_and_rls_guards_are_fail_closed(self):
        self.assertIn("key_hash)", self.sql)
        self.assertIn("ALTER TABLE api_keys FORCE ROW LEVEL SECURITY", self.sql)
        self.assertIn("CREATE POLICY api_keys_project_isolation", self.sql)
        self.assertIn("'capture:write' = ANY(scopes)", self.sql)
        self.assertIn("'runs:read' = ANY(scopes)", self.sql)
        self.assertIn("'replay:write' = ANY(scopes)", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0002_authorization')", self.sql)

class AdministrationMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = ADMIN_MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_transactional_and_versioned(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0002_administration')", self.sql)

    def test_jobs_and_mutation_records_are_project_scoped(self):
        for table in ("idempotency_keys", "deletion_requests", "audit_events"):
            self.assertIn(f"CREATE TABLE {table}", self.sql)
            self.assertIn(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", self.sql)
        self.assertIn("PRIMARY KEY (project_id, key)", self.sql)
        self.assertIn("UNIQUE (project_id, target_kind, target_id)", self.sql)

    def test_job_states_and_retention_are_bounded(self):
        self.assertIn("CREATE TABLE jobs", (Path(__file__).parents[1] / "migrations" / "0002_jobs.sql").read_text())
        self.assertIn("retention_days BETWEEN 1 AND 365", self.sql)


if __name__ == "__main__":
    unittest.main()


class PrivacyDeletionMigrationTests(unittest.TestCase):
    """0008 narrows immutability for deletion without opening it for edits."""

    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations"
                   / "0008_privacy_deletion.sql").read_text(encoding="utf-8")

    def test_migration_is_transactional_and_versioned(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES "
                      "('0008_privacy_deletion')", self.sql)

    def test_only_a_delete_is_ever_allowed(self):
        self.assertIn("TG_OP = 'DELETE'", self.sql)
        self.assertNotIn("TG_OP = 'UPDATE'", self.sql)

    def test_the_exception_requires_a_declaration(self):
        self.assertIn("current_setting('anvil.deletion', true) = 'on'", self.sql)

    def test_the_refusal_is_unchanged_for_everything_else(self):
        self.assertIn("immutable row cannot be changed in %", self.sql)
        self.assertIn("ERRCODE = '55000'", self.sql)

    def test_the_triggers_are_not_dropped_or_disabled(self):
        for escape in ("DROP TRIGGER", "DISABLE TRIGGER", "session_replication_role"):
            with self.subTest(escape=escape):
                self.assertNotIn(escape, self.sql)

    def test_the_migration_is_applied_in_ci(self):
        workflow = (Path(__file__).parents[1] / ".github" / "workflows"
                    / "ci.yml").read_text(encoding="utf-8")
        migration_runner = (Path(__file__).parents[1] / "scripts"
                            / "apply_migrations.py").read_text(encoding="utf-8")
        self.assertIn("python scripts/apply_migrations.py", workflow)
        self.assertIn('"0008_privacy_deletion"', migration_runner)


class ProjectRowSecurityMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations" / "0016_project_rls.sql").read_text(encoding="utf-8")

    def test_projects_are_isolated_by_the_transaction_project_scope(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("ALTER TABLE projects ENABLE ROW LEVEL SECURITY;", self.sql)
        self.assertIn("ALTER TABLE projects FORCE ROW LEVEL SECURITY;", self.sql)
        scope = "id = nullif(current_setting('anvil.project_id', true), '')::uuid"
        self.assertIn(f"USING ({scope})", self.sql)
        self.assertIn(f"WITH CHECK ({scope})", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0016_project_rls')", self.sql)


class OpenCaptureIndexMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations" / "0017_open_capture_index.sql").read_text(
            encoding="utf-8")

    def test_the_quota_index_covers_every_unsealed_state(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("CREATE INDEX runs_unsealed_capture_bytes ON runs (project_id) INCLUDE (capture_bytes)\n"
                      "    WHERE capture_status IN ('open', 'sealing');", self.sql)
        self.assertIn("DROP INDEX runs_open_capture_bytes;", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0017_open_capture_index')", self.sql)


class RetentionIndexMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations" / "0018_retention_index.sql").read_text(
            encoding="utf-8")

    def test_the_retention_indexes_cover_sealed_unheld_runs_by_age(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        sealed = "capture_status IN ('sealed_complete', 'sealed_incomplete') AND NOT retention_hold"
        self.assertIn(f"CREATE INDEX runs_retention_finished ON runs (project_id, finished_at)\n    WHERE {sealed};",
                      self.sql)
        self.assertIn(f"CREATE INDEX runs_retention_unfinished ON runs (project_id, created_at)\n    WHERE {sealed}\n"
                      "      AND finished_at IS NULL;", self.sql)
        self.assertIn("INSERT INTO schema_migrations (version) VALUES ('0018_retention_index')", self.sql)


class SpoolDeliveryMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations" / "0019_spool_delivery.sql").read_text(
            encoding="utf-8")

    def test_it_only_adds_a_defaulted_column_so_existing_events_read_as_live(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("COMMIT;", self.sql)
        self.assertIn("ALTER TABLE events ADD COLUMN delivered_from_spool boolean NOT NULL DEFAULT false;",
                      self.sql)
        statements = [line for line in self.sql.splitlines() if line and not line.startswith("--")]
        self.assertEqual(statements, [
            "BEGIN;",
            "ALTER TABLE events ADD COLUMN delivered_from_spool boolean NOT NULL DEFAULT false;",
            "INSERT INTO schema_migrations (version) VALUES ('0019_spool_delivery');",
            "COMMIT;"])


class HotCaptureBytesMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = (Path(__file__).parents[1] / "migrations" / "0020_hot_capture_bytes.sql").read_text(
            encoding="utf-8")

    def test_it_rebuilds_the_quota_index_without_covering_capture_bytes(self):
        self.assertTrue(self.sql.startswith("-- Copyright"))
        statements = [" ".join(statement.split()) + ";" for statement in "\n".join(
            line for line in self.sql.splitlines() if not line.startswith("--")).split(";")
            if statement.strip()]
        # The replacement builds under a temporary name first, so the build
        # holds only the SHARE lock CREATE INDEX takes: reads of runs go on.
        # Only the DROP and RENAME at the end take ACCESS EXCLUSIVE.
        self.assertEqual(statements, [
            "BEGIN;",
            "CREATE INDEX runs_unsealed_capture_bytes_new ON runs (project_id) "
            "WHERE capture_status IN ('open', 'sealing');",
            "DROP INDEX runs_unsealed_capture_bytes;",
            "ALTER INDEX runs_unsealed_capture_bytes_new RENAME TO runs_unsealed_capture_bytes;",
            "INSERT INTO schema_migrations (version) VALUES ('0020_hot_capture_bytes');",
            "COMMIT;"])


class IndexReplacementLockContractTests(unittest.TestCase):
    """A DROP INDEX takes ACCESS EXCLUSIVE on its table until COMMIT, which blocks
    reads. Dropping an index before building its replacement in the same
    transaction would hold that lock for the whole build (#529, PR 530)."""

    def test_no_migration_drops_an_index_before_building_its_replacement(self):
        import re

        for path in sorted((Path(__file__).parents[1] / "migrations").glob("*.sql")):
            sql = "\n".join(line.split("--", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
            statements = [" ".join(statement.split()) for statement in sql.split(";") if statement.strip()]
            dropped = set()
            for statement in statements:
                drop = re.match(r"DROP INDEX (?:IF EXISTS )?(\w+)", statement, re.IGNORECASE)
                # Renaming a replacement built earlier to the dropped name is the safe order.
                built = re.match(r"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?(\w+)", statement, re.IGNORECASE)
                if built:
                    self.assertNotIn(built.group(1), dropped,
                                     f"{path.name} drops {built.group(1)} before building its replacement")
                if drop:
                    dropped.add(drop.group(1))
