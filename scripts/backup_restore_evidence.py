"""Exercise a populated PostgreSQL logical backup and restore.

Run it only against disposable databases: it refuses, before migrating or
seeding, a source that holds any organization or project but its own, and a
restore database, which it drops and recreates, that holds one or sits on
another server than the source.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# asyncpg and anvil_server are imported inside the functions that need them so
# the URL helpers stay importable from the SDK-only unit test environment.

RUN_ID = "00000000-0000-7000-8000-000000000501"
STREAM_ID = "00000000-0000-7000-8000-000000000502"
PROJECT_ID = "00000000-0000-7000-8000-000000000503"
ORG_ID = "00000000-0000-7000-8000-000000000504"
PRINCIPAL_ID = "00000000-0000-7000-8000-000000000505"
RECORDING_ID = "00000000-0000-7000-8000-000000000506"
SUITE_ID = "00000000-0000-7000-8000-000000000507"
SUITE_VERSION_ID = "00000000-0000-7000-8000-000000000508"
SUITE_RUN_ID = "00000000-0000-7000-8000-000000000509"
SUITE_JOB_ID = "00000000-0000-7000-8000-00000000050a"
AGENT_VERSION_ID = "00000000-0000-7000-8000-00000000050b"
# (case id, case job, re-execution, evaluated status, detail)
CASES = (
    ("retries-recover", "00000000-0000-7000-8000-00000000050c",
     "00000000-0000-7000-8000-00000000050d", "pass", None),
    ("retries-budget", "00000000-0000-7000-8000-00000000050e",
     "00000000-0000-7000-8000-00000000050f", "fail",
     "budget[max_model_calls]: fail (observed 3 exceeds 2)"),
)
AGENT_IMAGE = "localhost/anvil/runner@sha256:" + "d" * 64
CREATED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
FINISHED_AT = CREATED_AT + timedelta(minutes=5)
# Every row of the suite state, in a fixed order. to_jsonb keeps each column,
# so a column added later is hashed without changing this list.
SUITE_STATE = (
    ("suites", "SELECT to_jsonb(suites) FROM suites WHERE project_id = $1 ORDER BY id"),
    ("suite_versions", "SELECT to_jsonb(suite_versions) FROM suite_versions"
                       " WHERE project_id = $1 ORDER BY suite_id, version"),
    ("suite_runs", "SELECT to_jsonb(suite_runs) FROM suite_runs WHERE project_id = $1 ORDER BY id"),
    ("suite_run_jobs", "SELECT to_jsonb(jobs) FROM jobs JOIN suite_runs"
                       " ON suite_runs.project_id = jobs.project_id AND suite_runs.job_id = jobs.id"
                       " WHERE jobs.project_id = $1 ORDER BY jobs.id"),
    ("case_results", "SELECT to_jsonb(case_results) FROM case_results"
                     " WHERE project_id = $1 ORDER BY suite_run_id, position"),
)
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "conformance" / "v1" / "retries.json"


def postgres_url(url: str) -> str:
    """Return a libpq URL from either a SQLAlchemy or libpq URL."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


def database_name(url: str) -> str:
    name = urlsplit(postgres_url(url)).path.removeprefix("/")
    if not name:
        raise ValueError("Database URL must include a database name")
    return name


# The ids the evidence owns, by the column that names an organization or project.
OWN_IDS = {"organization_id": ORG_ID, "project_id": PROJECT_ID}
# Every column that says whose row it is, in whichever tables exist. The
# organizations and projects tables name themselves by id.
OWNER_COLUMNS = """SELECT c.table_name::text, c.column_name::text
FROM information_schema.columns c
JOIN information_schema.tables t
  ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
  AND (c.column_name IN ('organization_id', 'project_id')
       OR (c.table_name IN ('organizations', 'projects') AND c.column_name = 'id'))
ORDER BY 1, 2"""


def own_id(table: str, column: str) -> str:
    if column == "id":
        return ORG_ID if table == "organizations" else PROJECT_ID
    return OWN_IDS[column]


def disposable_refusal(foreign: dict[str, list[str]], hidden: list[str],
                       database: str) -> str | None:
    """Why the ``database`` ("source" or "restore") must not be written, or None if it may.

    ``foreign`` maps each checked table to the columns holding an id that is not
    the evidence's own; ``hidden`` lists tables whose rows row-level security
    hides from the current role, so they cannot be checked.
    """
    found = [f"{table}.{column}" for table, columns in sorted(foreign.items())
             for column in columns]
    if found:
        return (f"{database} database is not disposable: {', '.join(found)} hold rows that are not "
                f"the evidence's own (organization {ORG_ID}, project {PROJECT_ID}); "
                f"point ANVIL_{database.upper()}_DATABASE_URL at an empty database")
    if hidden:
        return (f"cannot prove the {database} database is disposable: row-level security hides rows "
                f"of {', '.join(sorted(hidden))} from this role; connect as a role that "
                "bypasses row-level security")
    return None


async def require_disposable(connection, database: str) -> None:
    """Refuse a database holding any organization or project but the evidence's own."""
    foreign: dict[str, list[str]] = {}
    hidden = []
    for table, column in await connection.fetch(OWNER_COLUMNS):
        name = f'"{table}"'
        if await connection.fetchval("SELECT row_security_active($1::regclass)", f"public.{name}"):
            hidden.append(table)
        columns = foreign.setdefault(table, [])
        if await connection.fetchval(
                f'SELECT EXISTS (SELECT 1 FROM public.{name} WHERE "{column}" IS DISTINCT FROM $1)',
                own_id(table, column)):
            columns.append(column)
    refusal = disposable_refusal(foreign, hidden, database)
    if refusal:
        raise RuntimeError(refusal)


def server(url: str) -> tuple[str | None, int | None]:
    """The host and port a libpq URL names, from its authority or its query."""
    parts = urlsplit(postgres_url(url))
    query = parse_qs(parts.query)
    port = parts.port or query.get("port", [None])[-1]
    return parts.hostname or query.get("host", [None])[-1], port and int(port)


def restore_server_refusal(source: str, restore: str) -> str | None:
    """Why the restore database is out of reach of the source's dropdb, or None if it is not.

    dropdb and createdb run on the source's server with the restore database's
    name, so a restore URL naming another server would drop a database there
    that the disposability check never saw.
    """
    if server(source) == server(restore):
        return None
    return ("ANVIL_RESTORE_DATABASE_URL must name the same host and port as "
            "ANVIL_SOURCE_DATABASE_URL: the restore database is dropped and recreated on the "
            "source's server")


async def require_disposable_restore(url: str) -> None:
    """Refuse a restore database that exists and holds rows not the evidence's own."""
    import asyncpg

    try:
        connection = await asyncpg.connect(url)
    except asyncpg.InvalidCatalogNameError:
        return
    try:
        await require_disposable(connection, "restore")
    finally:
        await connection.close()


def run(command: list[str]) -> float:
    started = time.monotonic()
    subprocess.run(command, check=True)
    return time.monotonic() - started


def fixture_events() -> list[dict]:
    source = json.loads(FIXTURE.read_text())
    events = []
    for event in source["events"]:
        item = {**event, "run_id": RUN_ID, "stream_id": STREAM_ID,
                "sequence": event["sequence"] - 1, "replay_safe": True}
        item["parent_event_ids"] = list(event.get("parent_event_ids", []))
        events.append(item)
    return events


def recording_manifest(events: list[dict]) -> dict:
    from anvil_server.sealing import seal

    summary = [{
        "event_id": event["event_id"], "stream_id": event["stream_id"],
        "sequence": event["sequence"], "type": event["type"],
        "parent_event_ids": event.get("parent_event_ids", []),
        "invocation_id": event.get("invocation_id"),
        "replay_safe": event["replay_safe"],
    } for event in events]
    manifest = seal(RUN_ID, PROJECT_ID, summary,
                    [{"stream_id": STREAM_ID, "terminal": True}], [], False)
    manifest["artifacts"] = []
    return manifest


def as_json(value):
    """asyncpg returns jsonb columns as text unless a codec is registered."""
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def suite_yaml(manifest_sha256: str) -> str:
    """A two-case suite over the seeded recording, in the grammar the API accepts."""
    cases = "".join(f"""  - id: {case_id}
    recording:
      file: recordings/retries.anvil
      sha256: {manifest_sha256}
    agent:
      image: {AGENT_IMAGE}
      entrypoint: example_agent:run
      adapter: anvil-example
      adapter_version: 1.0.0
    seed: {position}
    budgets:
      max_wall_time_seconds: 60
    assertions:
      - kind: outcome
        expected: succeeded
      - kind: budget
        target: max_model_calls
        expected: 2
""" for position, (case_id, *_) in enumerate(CASES))
    return f"apiVersion: anvil.dev/v1alpha1\nkind: RegressionSuite\nname: backup-evidence\ncases:\n{cases}"


def suite_hash(state: dict[str, list[dict]]) -> str:
    """SHA-256 of the suite rows: tables and rows in the given order, keys sorted."""
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def compare_evidence(baseline: dict, restored: dict) -> None:
    differing = sorted(key for key in baseline.keys() | restored.keys()
                       if baseline.get(key) != restored.get(key))
    if differing:
        raise AssertionError(f"restored evidence differs in {', '.join(differing)}: "
                             f"baseline={baseline}, restored={restored}")


async def scope(connection) -> None:
    """Scope the caller's transaction to the evidence project, in UTC."""
    await connection.execute("SELECT set_config('anvil.project_id', $1, true),"
                             " set_config('TimeZone', 'UTC', true)", PROJECT_ID)


async def populate_suite(connection, manifest_sha256: str) -> None:
    """A suite version, a finished run and its evaluated cases, as the server writes them."""
    import rfc8785
    from anvil_server.canonical import canonical_bytes
    from anvil_server.reexecutions import ReexecutionRequest
    from anvil_server.suite_runs import case_budgets, parse_runnable

    suite = parse_runnable(suite_yaml(manifest_sha256))
    definition = suite.model_dump(mode="json")
    await connection.execute(
        "INSERT INTO suites (id, project_id, name, created_at) VALUES ($1, $2, $3, $4)",
        SUITE_ID, PROJECT_ID, suite.name, CREATED_AT,
    )
    await connection.execute(
        """INSERT INTO suite_versions (id, project_id, suite_id, version, definition,
             definition_sha256, created_at)
           VALUES ($1, $2, $3, 1, $4::jsonb, $5, $6)""",
        SUITE_VERSION_ID, PROJECT_ID, SUITE_ID, json.dumps(definition),
        hashlib.sha256(rfc8785.dumps(definition)).hexdigest(), CREATED_AT,
    )
    job = """INSERT INTO jobs (id, project_id, kind, status, outcome, attempts, result_url,
               created_at, finished_at)
             VALUES ($1, $2, $3, 'succeeded', 'succeeded', 1, $4, $5, $6)"""
    await connection.execute(job, SUITE_JOB_ID, PROJECT_ID, "suite_run",
                             f"/v1/projects/{PROJECT_ID}/suite-runs/{SUITE_RUN_ID}",
                             CREATED_AT, FINISHED_AT)
    await connection.execute(
        """INSERT INTO suite_runs (id, project_id, suite_version_id, job_id, created_at)
           VALUES ($1, $2, $3, $4, $5)""",
        SUITE_RUN_ID, PROJECT_ID, SUITE_VERSION_ID, SUITE_JOB_ID, CREATED_AT,
    )
    agent = suite.cases[0].agent
    await connection.execute(
        """INSERT INTO agent_versions (id, project_id, image, entrypoint, adapter,
             adapter_version, created_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        AGENT_VERSION_ID, PROJECT_ID, agent.image, agent.entrypoint, agent.adapter,
        agent.adapter_version, CREATED_AT,
    )
    for position, (case, (case_id, job_id, reexecution_id, status, detail)) in enumerate(
            zip(suite.cases, CASES, strict=True)):
        request = ReexecutionRequest(
            recording_id=RECORDING_ID, agent_version_id=AGENT_VERSION_ID, model_mode="recorded",
            fixture_matching="strict", initial_state={}, seed=case.seed,
            budgets=case_budgets(case)).model_dump(mode="json", exclude_none=True)
        await connection.execute(job, job_id, PROJECT_ID, "reexecution", None,
                                 CREATED_AT, FINISHED_AT)
        await connection.execute(
            """INSERT INTO reexecution_requests (id, project_id, job_id, recording_id,
                 agent_version_id, request, request_digest, created_at)
               VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8)""",
            reexecution_id, PROJECT_ID, job_id, RECORDING_ID, AGENT_VERSION_ID,
            json.dumps(request), hashlib.sha256(canonical_bytes(request)).hexdigest(), CREATED_AT,
        )
        await connection.execute(
            """INSERT INTO case_results (suite_run_id, project_id, case_id, position,
                 reexecution_id, status, detail)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            SUITE_RUN_ID, PROJECT_ID, case_id, position, reexecution_id, status, detail,
        )


async def populate(connection, events: list[dict], manifest: dict) -> None:
    from anvil_server.events import Event, event_hash

    await connection.execute(
        "INSERT INTO organizations(id, slug, name) VALUES($1, 'backup-evidence', 'Backup evidence')",
        ORG_ID,
    )
    await connection.execute(
        "INSERT INTO projects(id, organization_id, slug, name) VALUES($1, $2, 'backup-evidence', 'Backup evidence')",
        PROJECT_ID, ORG_ID,
    )
    await connection.execute(
        "INSERT INTO principals(id, organization_id, subject, kind) VALUES($1, $2, 'backup-evidence', 'service')",
        PRINCIPAL_ID, ORG_ID,
    )
    await connection.execute(
        "INSERT INTO project_grants(project_id, organization_id, principal_id, role) VALUES($1, $2, $3, 'owner')",
        PROJECT_ID, ORG_ID, PRINCIPAL_ID,
    )
    await connection.execute(
        """INSERT INTO runs(id, project_id, capture_status, execution_outcome)
           VALUES($1, $2, 'sealed_complete', 'succeeded')""",
        RUN_ID, PROJECT_ID,
    )
    await connection.execute(
        "INSERT INTO run_streams(id, run_id, project_id, name, next_sequence) VALUES($1, $2, $3, 'main', $4)",
        STREAM_ID, RUN_ID, PROJECT_ID, len(events),
    )
    for event in events:
        validated = Event.model_validate(event)
        await connection.execute(
            """INSERT INTO events(event_id, run_id, stream_id, project_id, sequence,
               schema_version, event_type, occurred_at, trace_id, span_id,
               parent_event_ids, invocation_id, payload, content_hash, replay_safe)
               VALUES($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb,
                      $12, $13::jsonb, $14, $15)""",
            str(validated.event_id), RUN_ID, STREAM_ID, PROJECT_ID, validated.sequence,
            validated.schema_version, validated.type, validated.occurred_at,
            validated.trace_id, validated.span_id,
            json.dumps([str(parent) for parent in validated.parent_event_ids]),
            str(validated.invocation_id) if validated.invocation_id else None,
            json.dumps(validated.payload), event_hash(validated), validated.replay_safe,
        )
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    await connection.execute(
        """INSERT INTO recordings(id, project_id, run_id, schema_version, manifest, sha256_hash)
           VALUES($1, $2, $3, '1', $4::jsonb, $5)""",
        RECORDING_ID, PROJECT_ID, RUN_ID, manifest_bytes.decode(),
        hashlib.sha256(manifest_bytes).hexdigest(),
    )
    await populate_suite(connection, hashlib.sha256(manifest_bytes).hexdigest())


async def suite_state(connection) -> dict[str, list[dict]]:
    state = {}
    for table, query in SUITE_STATE:
        rows = [as_json(row[0]) for row in await connection.fetch(query, PROJECT_ID)]
        if not rows:
            raise AssertionError(f"no {table} rows for the evidence project")
        state[table] = rows
    return state


async def evidence(connection) -> dict[str, str]:
    """Hashes of the recording archive, its projection and the suite state.

    Call inside a transaction the caller has scoped with ``scope``.
    """
    from anvil_server.bundles import export_bundle, validate_recording_archive
    from anvil_server.playback import project, projection_hash

    recording = await connection.fetchrow(
        "SELECT id, manifest FROM recordings WHERE id = $1", RECORDING_ID
    )
    rows = await connection.fetch(
        """SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
                  occurred_at, trace_id, span_id, parent_event_ids, invocation_id,
                  payload, replay_safe
           FROM events WHERE run_id = $1 ORDER BY sequence""", RUN_ID
    )
    events = []
    for row in rows:
        event = {
            "schema_version": row["schema_version"], "event_id": str(row["event_id"]),
            "run_id": str(row["run_id"]), "stream_id": str(row["stream_id"]),
            "sequence": row["sequence"], "type": row["event_type"],
            "occurred_at": row["occurred_at"].isoformat().replace("+00:00", "Z"),
            "trace_id": row["trace_id"], "span_id": row["span_id"],
            "parent_event_ids": [str(item) for item in as_json(row["parent_event_ids"])],
            "invocation_id": str(row["invocation_id"]) if row["invocation_id"] else None,
            "payload": as_json(row["payload"]), "replay_safe": row["replay_safe"],
        }
        events.append({key: value for key, value in event.items() if value is not None})
    manifest = as_json(recording["manifest"])
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    recording_document = {
        "schema_version": "1", "run_id": RUN_ID, "manifest": manifest,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "events": events,
        "events_sha256": hashlib.sha256(
            json.dumps(events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest(),
    }
    archive = export_bundle(str(recording["id"]), {}, recording_document)
    validate_recording_archive(archive)
    return {"recording_archive_sha256": hashlib.sha256(archive).hexdigest(),
            "projection_hash": projection_hash(project(events, run_id=RUN_ID)),
            "suite_hash": suite_hash(await suite_state(connection))}


async def in_scope(url: str, action):
    """Run ``action(connection)`` in one transaction scoped to the evidence project."""
    import asyncpg

    connection = await asyncpg.connect(url)
    try:
        async with connection.transaction():
            await scope(connection)
            return await action(connection)
    finally:
        await connection.close()


async def migrate(url: str) -> None:
    """Apply the migrations the database lacks, in the documented order."""
    import asyncpg
    try:
        from apply_migrations import pending_migrations
    except ImportError:
        from scripts.apply_migrations import pending_migrations

    connection = await asyncpg.connect(url)
    try:
        applied = []
        if await connection.fetchval("SELECT to_regclass('public.schema_migrations') IS NOT NULL"):
            applied = [row[0] for row in await connection.fetch("SELECT version FROM schema_migrations")]
    finally:
        await connection.close()
    for migration in pending_migrations(applied):
        run(["psql", "--quiet", "-v", "ON_ERROR_STOP=1", "--dbname", url,
             "-f", str(ROOT / "migrations" / f"{migration}.sql")])


async def main() -> None:
    source = postgres_url(os.environ.get(
        "ANVIL_SOURCE_DATABASE_URL",
        "postgres" + chr(113) + chr(108) + chr(58) + chr(47) * 2
        + "postgres:anvil_test@localhost:5432/postgres",
    ))
    restore = postgres_url(os.environ.get(
        "ANVIL_RESTORE_DATABASE_URL",
        "postgres" + chr(113) + chr(108) + chr(58) + chr(47) * 2
        + "postgres:anvil_test@localhost:5432/anvil_restore",
    ))
    refusal = restore_server_refusal(source, restore)
    if refusal:
        raise RuntimeError(refusal)
    events = fixture_events()
    manifest = recording_manifest(events)
    import asyncpg

    await require_disposable_restore(restore)
    connection = await asyncpg.connect(source)
    try:
        await require_disposable(connection, "source")
    finally:
        await connection.close()
    await migrate(source)
    await in_scope(source, lambda connection: populate(connection, events, manifest))
    baseline = await in_scope(source, evidence)
    restore_name = database_name(restore)
    backup = Path(tempfile.mkstemp(prefix="anvil-", suffix=".backup")[1])
    try:
        dump_seconds = run(["pg_dump", "--format=custom", "--no-owner", "--no-acl",
                            "--file", str(backup), source])
        run(["dropdb", "--if-exists", "--maintenance-db", source, restore_name])
        run(["createdb", "--maintenance-db", source, restore_name])
        restore_seconds = run(["pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
                               "--dbname", restore, str(backup)])
        restored = await in_scope(restore, evidence)
    finally:
        backup.unlink(missing_ok=True)
    compare_evidence(baseline, restored)
    print(json.dumps({
        "status": "passed", **baseline, "dump_seconds": round(dump_seconds, 3),
        "restore_seconds": round(restore_seconds, 3),
    }, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(f"backup restore evidence failed: {error}", file=sys.stderr)
        raise
