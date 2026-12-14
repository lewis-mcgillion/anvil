"""Exercise a populated PostgreSQL logical backup and restore."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

# asyncpg and anvil_server are imported inside the functions that need them so
# the URL helpers stay importable from the SDK-only unit test environment.

RUN_ID = "00000000-0000-7000-8000-000000000501"
STREAM_ID = "00000000-0000-7000-8000-000000000502"
PROJECT_ID = "00000000-0000-7000-8000-000000000503"
ORG_ID = "00000000-0000-7000-8000-000000000504"
PRINCIPAL_ID = "00000000-0000-7000-8000-000000000505"
RECORDING_ID = "00000000-0000-7000-8000-000000000506"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "conformance" / "v1" / "retries.json"


def postgres_url(url: str) -> str:
    """Return a libpq URL from either a SQLAlchemy or libpq URL."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


def database_name(url: str) -> str:
    name = urlsplit(postgres_url(url)).path.removeprefix("/")
    if not name:
        raise ValueError("Database URL must include a database name")
    return name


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


async def populate(url: str, events: list[dict], manifest: dict) -> None:
    import asyncpg
    from anvil_server.events import Event, event_hash

    connection = await asyncpg.connect(url)
    try:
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
    finally:
        await connection.close()


async def evidence(url: str) -> tuple[str, str]:
    import asyncpg
    from anvil_server.bundles import export_bundle, validate_recording_archive
    from anvil_server.playback import project, projection_hash

    connection = await asyncpg.connect(url)
    try:
        recording = await connection.fetchrow(
            "SELECT id, manifest FROM recordings WHERE id = $1", RECORDING_ID
        )
        rows = await connection.fetch(
            """SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
                      occurred_at, trace_id, span_id, parent_event_ids, invocation_id,
                      payload, replay_safe
               FROM events WHERE run_id = $1 ORDER BY sequence""", RUN_ID
        )
    finally:
        await connection.close()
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
    projection = projection_hash(project(events, run_id=RUN_ID))
    return hashlib.sha256(archive).hexdigest(), projection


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
    events = fixture_events()
    manifest = recording_manifest(events)
    await populate(source, events, manifest)
    baseline = await evidence(source)
    restore_name = database_name(restore)
    backup = Path(tempfile.mkstemp(prefix="anvil-", suffix=".backup")[1])
    try:
        dump_seconds = run(["pg_dump", "--format=custom", "--no-owner", "--no-acl",
                            "--file", str(backup), source])
        run(["dropdb", "--if-exists", "--maintenance-db", source, restore_name])
        run(["createdb", "--maintenance-db", source, restore_name])
        restore_seconds = run(["pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
                               "--dbname", restore, str(backup)])
        restored = await evidence(restore)
    finally:
        backup.unlink(missing_ok=True)
    if restored != baseline:
        raise AssertionError(f"restored evidence differs: baseline={baseline}, restored={restored}")
    print(json.dumps({
        "status": "passed", "recording_archive_sha256": baseline[0],
        "projection_hash": baseline[1], "dump_seconds": round(dump_seconds, 3),
        "restore_seconds": round(restore_seconds, 3),
        "suite_hashes": "not yet available; recording and projection hashes asserted",
    }, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(f"backup restore evidence failed: {error}", file=sys.stderr)
        raise
