"""Contract checks for the first PostgreSQL migration."""

from pathlib import Path
import re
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
        # ACCESS EXCLUSIVE comes first, so the DROP INDEX after the build is no
        # lock upgrade that could deadlock with a quota charge (PR 530). The
        # replacement builds under a temporary name and is renamed into place.
        self.assertEqual(statements, [
            "BEGIN;",
            "LOCK TABLE runs IN ACCESS EXCLUSIVE MODE;",
            "CREATE INDEX runs_unsealed_capture_bytes_new ON runs (project_id) "
            "WHERE capture_status IN ('open', 'sealing');",
            "DROP INDEX runs_unsealed_capture_bytes;",
            "ALTER INDEX runs_unsealed_capture_bytes_new RENAME TO runs_unsealed_capture_bytes;",
            "INSERT INTO schema_migrations (version) VALUES ('0020_hot_capture_bytes');",
            "COMMIT;"])


MIGRATIONS_DIR = Path(__file__).parents[1] / "migrations"

# PostgreSQL table lock modes, weakest first.
ACCESS_SHARE, ROW_SHARE, ROW_EXCLUSIVE, SHARE_UPDATE_EXCLUSIVE, SHARE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE, \
    ACCESS_EXCLUSIVE = range(1, 9)
LOCK_MODES = {"ACCESS SHARE": ACCESS_SHARE, "ROW SHARE": ROW_SHARE, "ROW EXCLUSIVE": ROW_EXCLUSIVE,
              "SHARE UPDATE EXCLUSIVE": SHARE_UPDATE_EXCLUSIVE, "SHARE": SHARE,
              "SHARE ROW EXCLUSIVE": SHARE_ROW_EXCLUSIVE, "EXCLUSIVE": EXCLUSIVE,
              "ACCESS EXCLUSIVE": ACCESS_EXCLUSIVE}
LOCK_NAMES = {rank: name for name, rank in LOCK_MODES.items()}

# Which modes each mode conflicts with: PostgreSQL 16 documentation, section 13.3.1
# "Table-Level Locks", Table 13.2 "Conflicting Lock Modes". A transaction's own locks
# never conflict with each other; another session's do.
LOCK_CONFLICTS = {
    ACCESS_SHARE: {ACCESS_EXCLUSIVE},
    ROW_SHARE: {EXCLUSIVE, ACCESS_EXCLUSIVE},
    ROW_EXCLUSIVE: {SHARE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE, ACCESS_EXCLUSIVE},
    SHARE_UPDATE_EXCLUSIVE: {SHARE_UPDATE_EXCLUSIVE, SHARE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE, ACCESS_EXCLUSIVE},
    SHARE: {ROW_EXCLUSIVE, SHARE_UPDATE_EXCLUSIVE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE, ACCESS_EXCLUSIVE},
    SHARE_ROW_EXCLUSIVE: {ROW_EXCLUSIVE, SHARE_UPDATE_EXCLUSIVE, SHARE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE,
                          ACCESS_EXCLUSIVE},
    EXCLUSIVE: {ROW_SHARE, ROW_EXCLUSIVE, SHARE_UPDATE_EXCLUSIVE, SHARE, SHARE_ROW_EXCLUSIVE, EXCLUSIVE,
                ACCESS_EXCLUSIVE},
    ACCESS_EXCLUSIVE: set(LOCK_NAMES),
}

# The modes the sessions running beside a migration hold: the API, the worker and
# ingest only read and write (SELECT: ACCESS SHARE; SELECT ... FOR UPDATE / FOR
# SHARE: ROW SHARE; INSERT, UPDATE, DELETE, MERGE: ROW EXCLUSIVE). SHARE and
# stronger come only from DDL and maintenance, and migrations are applied one at a
# time. A session holding SHARE that then writes would deadlock with any migration
# lock it let in, but such a session is itself a lock upgrade by this rule.
CONCURRENT_MODES = (ACCESS_SHARE, ROW_SHARE, ROW_EXCLUSIVE)

# The lock each ALTER TABLE subcommand takes, from the PostgreSQL 16 ALTER TABLE
# reference and section 13.3.1. A statement with several subcommands takes the
# strongest; any subcommand not listed takes ACCESS EXCLUSIVE.
ALTER_TABLE_LOCKS = (
    (r"VALIDATE CONSTRAINT ", SHARE_UPDATE_EXCLUSIVE),
    (r"ALTER (?:COLUMN )?\S+ SET STATISTICS ", SHARE_UPDATE_EXCLUSIVE),
    (r"ALTER (?:COLUMN )?\S+ (?:SET|RESET) ?\(", SHARE_UPDATE_EXCLUSIVE),
    (r"CLUSTER ON |SET WITHOUT CLUSTER$", SHARE_UPDATE_EXCLUSIVE),
    (r"ATTACH PARTITION ", SHARE_UPDATE_EXCLUSIVE),
    (r"ADD (?:CONSTRAINT \S+ )?FOREIGN KEY ", SHARE_ROW_EXCLUSIVE),
    (r"(?:ENABLE|DISABLE) (?:ALWAYS |REPLICA )?TRIGGER ", SHARE_ROW_EXCLUSIVE),
)
# Storage parameters ALTER TABLE ... SET (...) changes under SHARE UPDATE EXCLUSIVE.
WEAK_STORAGE_PARAMETERS = r"(?:fillfactor|parallel_workers|autovacuum_\w+|toast\.\w+)"

NAME = r'(?:(?:\w+|"(?:[^"]|"")+")\.)?(?:\w+|"(?:[^"]|"")+")'


def sql_statements(sql):
    """Split SQL into statements, dropping comments and respecting quotes and dollar quotes.
    Whitespace in each statement is collapsed to single spaces."""
    statements, current, i = [], [], 0
    while i < len(sql):
        char = sql[i]
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = len(sql) if end < 0 else end
            current.append(" ")
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = len(sql) if end < 0 else end + 2
            current.append(" ")
            continue
        if char in "'\"":
            end = i + 1
            while end < len(sql):
                if sql[end] == char:
                    if sql[end + 1:end + 2] == char:
                        end += 2
                        continue
                    break
                end += 1
            current.append(sql[i:end + 1])
            i = end + 1
            continue
        dollar = re.match(r"\$(?:[A-Za-z_]\w*)?\$", sql[i:])
        if dollar:
            tag = dollar.group(0)
            end = sql.find(tag, i + len(tag))
            end = len(sql) if end < 0 else end + len(tag)
            current.append(sql[i:end])
            i = end
            continue
        if char == ";":
            statements.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    statements.append("".join(current))
    return [" ".join(statement.split()) for statement in statements if statement.strip()]


def identifier(name):
    """The object a possibly schema-qualified, possibly quoted name refers to, in the
    public schema the migrations use: public.x, x and "x" are the same index."""
    parts = re.findall(r'"((?:[^"]|"")+)"|(\w+)', name)
    quoted, bare = parts[-1]
    return quoted.replace('""', '"') if quoted else bare.lower()


def top_level_split(text):
    """text split at the commas outside parentheses and quotes."""
    parts, depth, quote, start = [], 0, None, 0
    for i, char in enumerate(text):
        if quote:
            quote = None if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def alter_table_lock(subcommands):
    """The table lock an ALTER TABLE with these subcommands takes: the strongest any needs."""
    strongest = 0
    for subcommand in top_level_split(subcommands):
        mode = ACCESS_EXCLUSIVE
        for pattern, weaker in ALTER_TABLE_LOCKS:
            if re.match(pattern, subcommand, re.IGNORECASE):
                mode = weaker
                break
        parameters = re.match(r"SET ?\((.*)\)$", subcommand, re.IGNORECASE)
        if parameters and all(re.match(rf"{WEAK_STORAGE_PARAMETERS} ?(?:=|$)", parameter, re.IGNORECASE)
                              for parameter in top_level_split(parameters.group(1))):
            mode = SHARE_UPDATE_EXCLUSIVE
        strongest = max(strongest, mode)
    return strongest


def query_locks(statement):
    """The table locks a SELECT, INSERT, UPDATE, DELETE or MERGE takes, as (table, mode)
    pairs: ROW EXCLUSIVE on the table it writes, ROW SHARE on the tables a FOR UPDATE
    or FOR SHARE clause locks rows of, ACCESS SHARE on the other tables it reads.
    Other statements yield nothing; a function body is not run when it is created."""
    flags = re.IGNORECASE
    if not re.match(r"(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b", statement, flags):
        return []
    # Blank out literals, then mark each FROM, JOIN or USING that sits inside
    # parentheses which do not open a subquery (EXTRACT(epoch FROM t)): it names no table.
    text = re.sub(r"'(?:[^']|'')*'", "''", statement)
    text = re.sub(r"\$(\w*)\$.*?\$\1\$", "''", text)
    keep, stack = [], [True]
    for match in re.finditer(r"\(|\)|\b(?:FROM|JOIN|USING)\b|[^()]", text, flags):
        token = match.group(0)
        if token == "(":
            stack.append(bool(re.match(r"\s*(?:SELECT|WITH|VALUES)\b", text[match.end():], flags)))
        elif token == ")" and len(stack) > 1:
            stack.pop()
        elif len(token) > 1 and not stack[-1]:
            token = "_" * len(token)
        keep.append(token)
    text = "".join(keep)
    ctes = {identifier(name) for name in re.findall(rf"(?:WITH (?:RECURSIVE )?|, ?)({NAME}) AS (?:NOT )?(?:MATERIALIZED )?\(",
                                                    text, flags)}
    locks = []
    for name in re.findall(rf"(?<!FOR )(?<!KEY )(?<!DO )\b(?:UPDATE (?:ONLY )?|INSERT INTO |DELETE FROM (?:ONLY )?"
                           rf"|MERGE INTO (?:ONLY )?)({NAME})", text, flags):
        locks.append((identifier(name), ROW_EXCLUSIVE))
    read = []
    alias = r"(?: (?:AS )?(?!WHERE\b|JOIN\b|ON\b|USING\b|SET\b)\w+)?"
    for listed in re.finditer(rf"\b(?:FROM|JOIN|USING) (?:ONLY |LATERAL )?({NAME}{alias}(?: ?, ?{NAME}{alias})*)",
                              text, flags):
        for item in re.split(r" ?, ?", listed.group(1)):
            name = re.match(NAME, item).group(0)
            if identifier(name) not in ctes and not re.match(r"(?:SELECT|VALUES)$", name, flags):
                read.append(identifier(name))
    row_locked = re.search(rf"\bFOR (?:NO KEY UPDATE|UPDATE|KEY SHARE|SHARE)(?: OF ((?:{NAME})(?: ?, ?{NAME})*))?",
                           text, flags)
    if row_locked and row_locked.group(1):
        row_locked = {identifier(name) for name in re.findall(NAME, row_locked.group(1))}
    elif row_locked:
        row_locked = set(read)
    else:
        row_locked = set()
    for table in read:
        locks.append((table, ROW_SHARE if table in row_locked else ACCESS_SHARE))
    return locks


def table_locks(statement, index_tables):
    """The table locks a statement inside a migration's transaction takes, as
    (table, lock mode) pairs. Records the indexes it creates or renames in
    index_tables (index -> table). Statements run CONCURRENTLY cannot run in a
    transaction block, so they take no lock that is held to COMMIT; they yield
    nothing. ALTER TABLE takes the strongest lock its subcommands need
    (ALTER_TABLE_LOCKS); SELECT, INSERT, UPDATE, DELETE and MERGE take the locks
    query_locks reads."""
    flags = re.IGNORECASE
    match = re.match(rf"LOCK (?:TABLE )?(?:ONLY )?((?:{NAME})(?: ?, ?{NAME})*)"
                     r"(?: IN ((?:\w+ )*?\w+) MODE)?", statement, flags)
    if match:
        mode = LOCK_MODES[(match.group(2) or "ACCESS EXCLUSIVE").upper()]
        return [(identifier(name), mode) for name in re.findall(NAME, match.group(1))]
    match = re.match(rf"CREATE (?:UNIQUE )?INDEX (CONCURRENTLY )?(?:IF NOT EXISTS )?({NAME} )?ON (?:ONLY )?({NAME})",
                     statement, flags)
    if match:
        table = identifier(match.group(3))
        if match.group(2):
            index_tables[identifier(match.group(2))] = table
        return [] if match.group(1) else [(table, SHARE)]
    match = re.match(rf"DROP INDEX (CONCURRENTLY )?(?:IF EXISTS )?((?:{NAME})(?: ?, ?{NAME})*)", statement, flags)
    if match:
        if match.group(1):
            return []
        locks = []
        for name in re.findall(NAME, match.group(2)):
            if identifier(name) not in index_tables:
                raise AssertionError(f"cannot tell which table index {name} belongs to: {statement}")
            locks.append((index_tables[identifier(name)], ACCESS_EXCLUSIVE))
        return locks
    match = re.match(rf"ALTER INDEX (?:IF EXISTS )?({NAME}) RENAME TO ({NAME})", statement, flags)
    if match:
        # A rename locks the index, not its table.
        index_tables[identifier(match.group(2))] = index_tables.get(identifier(match.group(1)))
        return []
    locks = query_locks(statement)
    match = re.match(rf"ALTER TABLE (?:IF EXISTS )?(?:ONLY )?({NAME}) ?", statement, flags)
    if match:
        locks.append((identifier(match.group(1)), alter_table_lock(statement[match.end():])))
    match = re.match(rf"(?:CREATE|DROP) POLICY {NAME} ON ({NAME})", statement, flags)
    if match:
        locks.append((identifier(match.group(1)), ACCESS_EXCLUSIVE))
    match = re.match(rf"CREATE (?:OR REPLACE )?TRIGGER .*? ON ({NAME})", statement, flags)
    if match:
        locks.append((identifier(match.group(1)), SHARE_ROW_EXCLUSIVE))
    if re.match(r"(?:CREATE|ALTER) TABLE ", statement, flags):
        # A foreign key adds triggers to the table it references.
        locks.extend((identifier(name), SHARE_ROW_EXCLUSIVE)
                     for name in re.findall(rf"REFERENCES ({NAME})", statement, flags))
    return locks


def admitted_modes(held):
    """The CONCURRENT_MODES another session may hold on a table while this
    transaction holds the modes in held: those none of them conflicts with."""
    return [mode for mode in CONCURRENT_MODES if not any(mode in LOCK_CONFLICTS[own] for own in held)]


def lock_upgrades(sql, index_tables):
    """Each place where the migration, inside one transaction, holds a lock on an
    existing table and then asks for a lock on it that conflicts with a mode the
    held locks let other sessions hold. A session that came in under the held
    lock then blocks the request, and if it waits on the migration in turn (for a
    write the held lock blocks, or for a row the migration changed) the two
    deadlock and PostgreSQL rolls one back (#529, PR 530, #531). Taking the
    strongest lock first, with LOCK TABLE ... IN ACCESS EXCLUSIVE MODE, admits no
    one, so nothing later can wait on another session."""
    created = set()
    held = {}
    upgrades = []
    for statement in sql_statements(sql):
        if re.match(r"(?:COMMIT|END|ROLLBACK|ABORT)\b", statement, re.IGNORECASE):
            held.clear()
            continue
        match = re.match(rf"CREATE (?:UNLOGGED )?TABLE (?:IF NOT EXISTS )?({NAME})", statement, re.IGNORECASE)
        if match:
            # Nobody else can see a table until the migration commits.
            created.add(identifier(match.group(1)))
        for table, mode in table_locks(statement, index_tables):
            if table in created:
                continue
            modes = held.setdefault(table, set())
            blocked = [other for other in admitted_modes(modes) if other in LOCK_CONFLICTS[mode]]
            if modes and blocked:
                upgrades.append(f"{statement!r} asks for {LOCK_NAMES[mode]} on {table} while holding "
                                f"{', '.join(LOCK_NAMES[own] for own in sorted(modes))}, which let other "
                                f"sessions hold {', '.join(LOCK_NAMES[other] for other in blocked)}")
            modes.add(mode)
    return upgrades


def drops_before_rebuild(sql, index_tables):
    """Each index the migration drops and then gives back its name to, by building it
    again or renaming a replacement to it, while the drop's ACCESS EXCLUSIVE lock on
    the table was not asked for explicitly first. Such a migration blocks reads for
    the whole build without saying so. A CONCURRENTLY drop or build runs outside a
    transaction block and holds no lock across statements, so it is not counted."""
    flags = re.IGNORECASE
    explicit = set()
    dropped = {}
    built_after_drop = set()
    found = []
    for statement in sql_statements(sql):
        locks = table_locks(statement, index_tables)
        if re.match(r"LOCK ", statement, flags):
            explicit.update(table for table, mode in locks if mode == ACCESS_EXCLUSIVE)
            continue
        drop = re.match(rf"DROP INDEX (?:IF EXISTS )?((?:{NAME})(?: ?, ?{NAME})*)", statement, flags)
        if drop and not re.match(r"DROP INDEX CONCURRENTLY ", statement, flags):
            for (table, _), name in zip(locks, re.findall(NAME, drop.group(1))):
                dropped[identifier(name)] = table
            continue
        name = None
        built = re.match(rf"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?({NAME}) ON", statement, flags)
        if built and dropped:
            built_after_drop.add(identifier(built.group(1)))
            name = identifier(built.group(1))
        renamed = re.match(rf"ALTER INDEX (?:IF EXISTS )?({NAME}) RENAME TO ({NAME})", statement, flags)
        if renamed and identifier(renamed.group(1)) in built_after_drop:
            name = identifier(renamed.group(2))
        if name in dropped and dropped[name] not in explicit:
            found.append(f"drops {name} and builds it back without LOCK TABLE {dropped[name]} "
                         "IN ACCESS EXCLUSIVE MODE first")
    return found


def migration_index_tables():
    """index -> table for every index the migrations before the one checked create."""
    index_tables = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        for statement in sql_statements(path.read_text(encoding="utf-8")):
            table_locks(statement, index_tables)
    return index_tables


class IndexReplacementLockContractTests(unittest.TestCase):
    """A DROP INDEX takes ACCESS EXCLUSIVE on its table until COMMIT, which blocks
    reads. Dropping an index before building its replacement in the same
    transaction holds that lock for the whole build (#529, PR 530). A migration
    may do that only when it says so with an explicit LOCK TABLE first."""

    def test_no_migration_silently_drops_an_index_before_building_its_replacement(self):
        index_tables = migration_index_tables()
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            with self.subTest(migration=path.name):
                self.assertEqual(drops_before_rebuild(path.read_text(encoding="utf-8"), dict(index_tables)), [])

    def test_the_guard_reads_names_as_postgresql_does(self):
        tables = {"x": "t", "a": "t"}
        for sql in ("DROP INDEX x; CREATE INDEX x ON t (c);",
                    "DROP INDEX x; CREATE INDEX x_new ON t (c); ALTER INDEX x_new RENAME TO x;",
                    "DROP INDEX public.x; CREATE INDEX x ON t (c);",
                    'DROP INDEX "x"; CREATE INDEX public."x" ON t (c);',
                    "drop index if exists X; create unique index x on t (c);"):
            with self.subTest(sql=sql):
                self.assertNotEqual(drops_before_rebuild(sql, dict(tables)), [])
        for sql in ("DROP INDEX CONCURRENTLY a; CREATE INDEX CONCURRENTLY b ON t (x);",
                    "DROP INDEX CONCURRENTLY x; CREATE INDEX CONCURRENTLY x ON t (c);",
                    "DROP INDEX a; CREATE INDEX b ON t (c);",
                    'DROP INDEX x; CREATE INDEX "X" ON t (c);',
                    "LOCK TABLE t IN ACCESS EXCLUSIVE MODE; DROP INDEX x; CREATE INDEX x ON t (c);",
                    "CREATE INDEX x_new ON t (c); DROP INDEX x; ALTER INDEX x_new RENAME TO x;"):
            with self.subTest(sql=sql):
                self.assertEqual(drops_before_rebuild(sql, dict(tables)), [])


class MigrationLockUpgradeContractTests(unittest.TestCase):
    """A migration must not take a lock on a table and later, in the same
    transaction, ask for one that conflicts with a mode the first let ingest hold.
    Live ingest deadlocks with it: a quota charge reads runs (ROW SHARE from SELECT
    ... FOR UPDATE), then its UPDATE waits on the migration's SHARE lock from CREATE
    INDEX, and the migration's later DROP INDEX waits for ACCESS EXCLUSIVE on the
    charge. PostgreSQL rolls the migration back (#529, PR 530). An UPDATE followed
    by ALTER TABLE deadlocks the same way through the rows it changed (#531). Take
    the strongest lock first with LOCK TABLE."""

    # Published migrations are never edited. 0017 builds runs_unsealed_capture_bytes
    # (SHARE on runs) and then drops runs_open_capture_bytes (ACCESS EXCLUSIVE on
    # runs), so it can deadlock with ingest in the same way. It has already been
    # applied wherever 0020 runs; a fresh install applies it to an empty runs table.
    PUBLISHED_WITH_UPGRADE = {"0017_open_capture_index.sql"}

    def test_no_migration_upgrades_a_write_blocking_lock(self):
        index_tables = migration_index_tables()
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            with self.subTest(migration=path.name):
                upgrades = lock_upgrades(path.read_text(encoding="utf-8"), dict(index_tables))
                if path.name in self.PUBLISHED_WITH_UPGRADE:
                    self.assertNotEqual(upgrades, [], f"{path.name} no longer upgrades; drop it from the list")
                else:
                    self.assertEqual(upgrades, [])

    def test_the_guard_finds_an_upgrade_and_accepts_the_strongest_lock_first(self):
        tables = {"x": "runs", "y": "runs"}
        for sql in ("CREATE INDEX x_new ON runs (c); DROP INDEX x;",
                    "CREATE INDEX x_new ON public.runs (c); ALTER TABLE runs ADD COLUMN d int;",
                    'CREATE INDEX x_new ON "runs" (c); DROP INDEX public."y";',
                    "LOCK TABLE runs IN SHARE MODE; DROP INDEX x;",
                    "CREATE TABLE f (r uuid REFERENCES runs(id)); ALTER TABLE runs ADD COLUMN d int;"):
            with self.subTest(sql=sql):
                self.assertNotEqual(lock_upgrades(sql, dict(tables)), [])
        for sql in ("LOCK TABLE runs IN ACCESS EXCLUSIVE MODE; CREATE INDEX x_new ON runs (c); DROP INDEX x;",
                    "LOCK runs; CREATE INDEX x_new ON runs (c); DROP INDEX x;",
                    "DROP INDEX x; CREATE INDEX x ON runs (c);",
                    "ALTER TABLE runs ADD COLUMN d int; CREATE INDEX x_new ON runs (d);",
                    "CREATE INDEX a ON runs (c); CREATE INDEX b ON runs (d);",
                    "CREATE INDEX CONCURRENTLY x_new ON runs (c); DROP INDEX CONCURRENTLY x;",
                    "CREATE TABLE f (c int); CREATE INDEX f_c ON f (c); ALTER TABLE f ADD COLUMN d int;",
                    "CREATE INDEX x_new ON runs (c); DROP INDEX z_on_other;"):
            with self.subTest(sql=sql):
                self.assertEqual(lock_upgrades(sql, dict(tables, z_on_other="other")), [])

    def test_the_statement_splitter_keeps_function_bodies_and_strings_whole(self):
        sql = ("-- DROP INDEX a;\nCREATE FUNCTION f() RETURNS int AS $body$ BEGIN; DROP INDEX b; END $body$;\n"
               "/* ALTER TABLE runs; */ INSERT INTO t VALUES ('a;b', 'it''s');")
        self.assertEqual(sql_statements(sql), [
            "CREATE FUNCTION f() RETURNS int AS $body$ BEGIN; DROP INDEX b; END $body$",
            "INSERT INTO t VALUES ('a;b', 'it''s')"])


# (id, migration SQL, whether the guard rejects it). Indexes x and y are on runs,
# z_on_other on other. Each rejected shape lets ingest (ROW SHARE from SELECT ...
# FOR UPDATE, then ROW EXCLUSIVE from UPDATE) in under its first lock and then
# waits on it; each accepted one does not.
LOCK_SHAPES = [
    ("issue-529-create-index-then-drop-index", "CREATE INDEX x_new ON runs (c); DROP INDEX x;", True),
    ("issue-531-update-then-add-column", "UPDATE runs SET c = 0; ALTER TABLE runs ADD COLUMN d int;", True),
    ("insert-then-add-column", "INSERT INTO runs (c) VALUES (1); ALTER TABLE runs ADD COLUMN d int;", True),
    ("delete-then-drop-index", "DELETE FROM runs WHERE c = 0; DROP INDEX x;", True),
    ("update-then-create-index", "UPDATE runs SET c = 0; CREATE INDEX x_new ON runs (c);", True),
    ("select-for-update-then-add-column",
     "SELECT id FROM runs WHERE c = 0 FOR UPDATE; ALTER TABLE runs ADD COLUMN d int;", True),
    ("select-for-key-share-then-lock-exclusive",
     "SELECT id FROM runs FOR KEY SHARE; LOCK TABLE runs IN EXCLUSIVE MODE;", True),
    ("select-then-add-column", "SELECT count(*) FROM runs; ALTER TABLE runs ADD COLUMN d int;", True),
    ("insert-select-then-add-column",
     "INSERT INTO other (c) SELECT c FROM runs; ALTER TABLE runs ADD COLUMN d int;", True),
    ("cte-update-then-add-column",
     "WITH moved AS (UPDATE runs SET c = 0 RETURNING id) SELECT count(*) FROM moved; "
     "ALTER TABLE runs ADD COLUMN d int;", True),
    ("qualified-update-then-quoted-alter",
     'UPDATE public.runs SET c = 0; ALTER TABLE "runs" ALTER COLUMN c SET NOT NULL;', True),
    ("create-index-then-add-column", "CREATE INDEX x_new ON runs (c); ALTER TABLE runs ADD COLUMN d int;", True),
    ("create-index-then-set-not-null",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs ALTER COLUMN c SET NOT NULL;", True),
    ("create-index-then-validate-and-add-column",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs VALIDATE CONSTRAINT k, ADD COLUMN d int;", True),
    ("create-index-then-access-exclusive-storage-parameter",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs SET (fillfactor = 90, user_catalog_table = true);", True),
    ("lock-share-then-drop-index", "LOCK TABLE runs IN SHARE MODE; DROP INDEX x;", True),
    ("lock-share-row-exclusive-then-exclusive",
     "LOCK TABLE runs IN SHARE ROW EXCLUSIVE MODE; LOCK TABLE runs IN EXCLUSIVE MODE;", True),
    ("lock-exclusive-then-access-exclusive",
     "LOCK TABLE runs IN EXCLUSIVE MODE; LOCK TABLE runs IN ACCESS EXCLUSIVE MODE;", True),
    ("create-index-then-lock-access-exclusive",
     "CREATE INDEX x_new ON runs (c); LOCK TABLE runs IN ACCESS EXCLUSIVE MODE; DROP INDEX x;", True),
    ("foreign-key-then-drop-index",
     "CREATE TABLE f (r uuid REFERENCES runs (id)); DROP INDEX y;", True),
    ("issue-531-validate-constraint-after-create-index",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs VALIDATE CONSTRAINT runs_fk;", False),
    ("set-statistics-after-create-index",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs ALTER COLUMN c SET STATISTICS 500;", False),
    ("set-fillfactor-after-create-index",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs SET (fillfactor = 90, autovacuum_enabled = false);", False),
    ("cluster-on-after-create-index", "CREATE INDEX x_new ON runs (c); ALTER TABLE runs CLUSTER ON x_new;", False),
    ("add-foreign-key-after-create-index",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs ADD CONSTRAINT runs_fk FOREIGN KEY (p) "
     "REFERENCES projects (id) NOT VALID;", False),
    ("enable-trigger-after-create-index",
     "CREATE INDEX x_new ON runs (c); ALTER TABLE runs ENABLE TRIGGER runs_t;", False),
    ("two-index-builds", "CREATE INDEX a ON runs (c); CREATE INDEX b ON runs (d);", False),
    ("update-then-validate-constraint", "UPDATE runs SET c = 0; ALTER TABLE runs VALIDATE CONSTRAINT runs_fk;", False),
    ("select-for-update-then-update", "SELECT id FROM runs FOR UPDATE; UPDATE runs SET c = 0;", False),
    ("lock-access-exclusive-first",
     "LOCK TABLE runs IN ACCESS EXCLUSIVE MODE; UPDATE runs SET c = 0; CREATE INDEX x_new ON runs (c); "
     "DROP INDEX x; ALTER TABLE runs ADD COLUMN d int;", False),
    ("bare-lock-first", "LOCK runs; CREATE INDEX x_new ON runs (c); DROP INDEX x;", False),
    ("add-column-first", "ALTER TABLE runs ADD COLUMN d int; UPDATE runs SET d = 0; CREATE INDEX x_new ON runs (d);",
     False),
    ("drop-index-first", "DROP INDEX x; CREATE INDEX x ON runs (c);", False),
    ("concurrently-build-and-drop", "CREATE INDEX CONCURRENTLY x_new ON runs (c); DROP INDEX CONCURRENTLY x;", False),
    ("new-table", "CREATE TABLE f (c int); INSERT INTO f VALUES (1); CREATE INDEX f_c ON f (c); "
     "ALTER TABLE f ADD COLUMN d int;", False),
    ("update-other-table-then-alter-runs", "UPDATE other SET c = 0; ALTER TABLE runs ADD COLUMN d int;", False),
    ("create-index-then-drop-index-on-other-table", "CREATE INDEX x_new ON runs (c); DROP INDEX z_on_other;", False),
    ("update-committed-before-alter",
     "BEGIN; UPDATE runs SET c = 0; COMMIT; BEGIN; ALTER TABLE runs ADD COLUMN d int; COMMIT;", False),
    ("extract-from-is-no-table",
     "SELECT extract(epoch FROM runs) FROM other; ALTER TABLE runs ADD COLUMN d int;", False),
    ("function-body-is-not-run",
     "CREATE FUNCTION f() RETURNS void AS $$ UPDATE runs SET c = 0 $$ LANGUAGE sql; "
     "ALTER TABLE runs ADD COLUMN d int;", False),
]


class PostgresLockConflictGuardTests(unittest.TestCase):
    """The lock-upgrade guard follows PostgreSQL's table lock conflicts (#531)."""

    TABLES = {"x": "runs", "y": "runs", "z_on_other": "other"}

    def test_a_write_then_alter_table_on_the_same_table_is_an_upgrade(self):
        self.assertNotEqual(lock_upgrades(
            "UPDATE runs SET capture_bytes = 0; ALTER TABLE runs ADD COLUMN d int;", dict(self.TABLES)), [])

    def test_validate_constraint_after_create_index_is_no_upgrade(self):
        self.assertEqual(lock_upgrades(
            "CREATE INDEX x_new ON runs (c); ALTER TABLE runs VALIDATE CONSTRAINT runs_fk;", dict(self.TABLES)), [])

    def test_the_guard_judges_each_shape(self):
        self.assertEqual(len({shape_id for shape_id, _, _ in LOCK_SHAPES}), len(LOCK_SHAPES))
        for shape_id, sql, rejected in LOCK_SHAPES:
            with self.subTest(shape=shape_id):
                self.assertTrue(shape_id.isascii())
                self.assertEqual(lock_upgrades(sql, dict(self.TABLES)) != [], rejected)

    def test_the_conflict_table_is_symmetric(self):
        for mode, conflicts in LOCK_CONFLICTS.items():
            for other in conflicts:
                with self.subTest(mode=LOCK_NAMES[mode], other=LOCK_NAMES[other]):
                    self.assertIn(mode, LOCK_CONFLICTS[other])

    def test_each_statement_takes_its_documented_lock(self):
        for statement, locks in (
                ("SELECT * FROM runs", [("runs", ACCESS_SHARE)]),
                ("SELECT * FROM runs r JOIN events e ON true", [("runs", ACCESS_SHARE), ("events", ACCESS_SHARE)]),
                ("SELECT * FROM runs, events", [("runs", ACCESS_SHARE), ("events", ACCESS_SHARE)]),
                ("SELECT 1 FROM runs FOR UPDATE", [("runs", ROW_SHARE)]),
                ("SELECT 1 FROM runs JOIN events ON true FOR NO KEY UPDATE OF events",
                 [("runs", ACCESS_SHARE), ("events", ROW_SHARE)]),
                ("UPDATE runs SET c = 1", [("runs", ROW_EXCLUSIVE)]),
                ("INSERT INTO runs (c) VALUES (1) ON CONFLICT (c) DO UPDATE SET c = 2", [("runs", ROW_EXCLUSIVE)]),
                ("DELETE FROM runs", [("runs", ROW_EXCLUSIVE), ("runs", ACCESS_SHARE)]),
                ("SELECT substring('a FROM b' FROM 1) FROM runs", [("runs", ACCESS_SHARE)]),
                ("CREATE INDEX i ON runs (c)", [("runs", SHARE)]),
                ("CREATE INDEX CONCURRENTLY i ON runs (c)", []),
                ("DROP INDEX x", [("runs", ACCESS_EXCLUSIVE)]),
                ("LOCK TABLE runs IN ROW EXCLUSIVE MODE", [("runs", ROW_EXCLUSIVE)]),
                ("ALTER TABLE runs ADD COLUMN d int", [("runs", ACCESS_EXCLUSIVE)]),
                ("ALTER TABLE runs VALIDATE CONSTRAINT k", [("runs", SHARE_UPDATE_EXCLUSIVE)]),
                ("ALTER TABLE runs ALTER c SET STATISTICS 100", [("runs", SHARE_UPDATE_EXCLUSIVE)]),
                ("ALTER TABLE runs ALTER COLUMN c SET (n_distinct = 10)", [("runs", SHARE_UPDATE_EXCLUSIVE)]),
                ("ALTER TABLE runs SET WITHOUT CLUSTER", [("runs", SHARE_UPDATE_EXCLUSIVE)]),
                ("ALTER TABLE runs DISABLE TRIGGER t", [("runs", SHARE_ROW_EXCLUSIVE)]),
                ("ALTER TABLE runs VALIDATE CONSTRAINT k, DISABLE TRIGGER t", [("runs", SHARE_ROW_EXCLUSIVE)]),
                ("ALTER TABLE runs ADD FOREIGN KEY (p) REFERENCES projects (id)",
                 [("runs", SHARE_ROW_EXCLUSIVE), ("projects", SHARE_ROW_EXCLUSIVE)]),
                ("ALTER TABLE runs ENABLE ROW LEVEL SECURITY", [("runs", ACCESS_EXCLUSIVE)])):
            with self.subTest(statement=statement):
                self.assertEqual(table_locks(statement, dict(self.TABLES)), locks)

    def test_the_guards_reject_both_earlier_versions_of_0020(self):
        tables = migration_index_tables()
        drop_first = ("BEGIN; DROP INDEX runs_unsealed_capture_bytes; CREATE INDEX runs_unsealed_capture_bytes "
                      "ON runs (project_id) WHERE capture_status IN ('open', 'sealing'); COMMIT;")
        build_first = ("BEGIN; CREATE INDEX runs_unsealed_capture_bytes_new ON runs (project_id) "
                       "WHERE capture_status IN ('open', 'sealing'); DROP INDEX runs_unsealed_capture_bytes; "
                       "ALTER INDEX runs_unsealed_capture_bytes_new RENAME TO runs_unsealed_capture_bytes; COMMIT;")
        self.assertNotEqual(drops_before_rebuild(drop_first, dict(tables)), [])
        self.assertNotEqual(lock_upgrades(build_first, dict(tables)), [])
        current = (MIGRATIONS_DIR / "0020_hot_capture_bytes.sql").read_text(encoding="utf-8")
        self.assertEqual(drops_before_rebuild(current, dict(tables)), [])
        self.assertEqual(lock_upgrades(current, dict(tables)), [])
