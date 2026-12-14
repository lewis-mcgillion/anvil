"""Lease-bound export of a sealed recording into a stored, verified archive."""

import hashlib
import json
from datetime import timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .bundles import export_bundle, import_bundle, validate_recording_archive
from .database import project_connection
from .identifiers import new_uuid7
from .jobs import JobQueue, LeaseLost, claim_success


class ExportUnavailable(ValueError):
    pass


async def _archive(connection, project_id: UUID, recording_id: UUID,
                   include_artifacts: bool) -> bytes:
    recording = (await connection.execute(text("""
        SELECT run_id, manifest, sha256_hash FROM recordings
        WHERE id = :recording AND project_id = :project
    """), {"recording": recording_id, "project": project_id})).mappings().first()
    if recording is None:
        raise ExportUnavailable("Recording is no longer available")
    events = (await connection.execute(text("""
        SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
               occurred_at, trace_id, span_id, parent_event_ids, invocation_id, payload, replay_safe
        FROM events WHERE project_id = :project AND run_id = :run
        ORDER BY stream_id, sequence
    """), {"project": project_id, "run": recording["run_id"]})).mappings().all()
    artifacts = (await connection.execute(text("""
        SELECT name, content FROM artifacts WHERE project_id = :project AND run_id = :run
        ORDER BY id
    """), {"project": project_id, "run": recording["run_id"]})).mappings().all() if include_artifacts else []
    payload = {"schema_version": "1", "run_id": str(recording["run_id"]),
               "manifest": recording["manifest"], "manifest_sha256": recording["sha256_hash"],
               "events": [{"event_id": str(event["event_id"]), "run_id": str(event["run_id"]),
                           "stream_id": str(event["stream_id"]), "sequence": event["sequence"],
                           "schema_version": event["schema_version"], "type": event["event_type"],
                           "occurred_at": event["occurred_at"].isoformat(),
                           "trace_id": event["trace_id"], "span_id": event["span_id"],
                           "parent_event_ids": event["parent_event_ids"],
                           "invocation_id": str(event["invocation_id"]) if event["invocation_id"] else None,
                           "payload": event["payload"], "replay_safe": event["replay_safe"]}
                          for event in events]}
    payload["events_sha256"] = hashlib.sha256(json.dumps(
        payload["events"], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()
    archive = export_bundle(str(recording_id), {artifact["name"]: bytes(artifact["content"])
                                                for artifact in artifacts}, payload)
    manifest, _ = import_bundle(archive)
    if include_artifacts or not manifest["recording"]["manifest"].get("artifacts"):
        validate_recording_archive(archive)
    exported = manifest["recording"]["manifest"]
    digest = hashlib.sha256(json.dumps(exported, sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
    if digest != recording["sha256_hash"] or exported.get("project_id") != str(project_id):
        raise ValueError("Exported manifest does not match the sealed recording")
    return archive


async def run_export(engine: AsyncEngine, project_id: UUID, job_id: UUID,
                     lease_token: UUID) -> bool:
    """Build, verify and store one export under an already-held lease.

    The archive and the job's success commit in one transaction fenced by the
    lease, so a cancelled or reclaimed lease stores nothing.
    """
    queue = JobQueue(engine, timedelta(seconds=30))
    try:
        async with project_connection(engine, project_id) as connection:
            request = (await connection.execute(text("""
                SELECT recording_id, include_artifacts FROM archive_exports
                WHERE project_id = :project AND job_id = :job
            """), {"project": project_id, "job": job_id})).mappings().first()
            if request is None:
                raise ExportUnavailable("Export request is no longer available")
            archive = await _archive(connection, project_id, request["recording_id"],
                                     request["include_artifacts"])
            stored = await connection.execute(text("""
                UPDATE archive_exports SET content = :content, sha256_hash = :hash
                WHERE project_id = :project AND job_id = :job AND content IS NULL
            """), {"project": project_id, "job": job_id, "content": archive,
                   "hash": hashlib.sha256(archive).hexdigest()})
            if stored.rowcount != 1:
                raise ExportUnavailable("Export was already stored or removed")
            await claim_success(connection, project_id, job_id, lease_token,
                                f"/v1/projects/{project_id}/recordings/"
                                f"{request['recording_id']}/archive")
    except LeaseLost:
        await queue.release(project_id, job_id, lease_token, "export lease lost")
        return False
    except (ValueError, KeyError, TypeError):
        await queue.release(project_id, job_id, lease_token, "export integrity check failed")
        return False
    return True


async def process_export(engine: AsyncEngine, project_id: UUID, job_id: UUID) -> bool:
    token = new_uuid7()
    if await JobQueue(engine, timedelta(seconds=30)).acquire_job(project_id, job_id, token) is None:
        return False
    return await run_export(engine, project_id, job_id, token)
