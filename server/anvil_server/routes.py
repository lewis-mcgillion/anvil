"""Project-authorized recording and administration routes."""

from __future__ import annotations

import json
import asyncio
import base64
import binascii
import hashlib
import re
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from .capture import CaptureConflict, create_run, ingest, seal_run, queue_seal
from .comparisons import (ComparisonError, get_comparison, queue_comparison,
                          get_report, list_divergences)
from .divergence import CATEGORIES as DIVERGENCE_CATEGORIES
from .auth import bearer_token, issue_key, key_hash, validate_scopes
from . import audit
from .bundles import (MAX_ARTIFACT, MAX_BUNDLE, export_bundle, validate_artifact_name,
                      verify_importable_recording)
from .identifiers import new_uuid7
from .database import project_connection
from .events import (Conflict, is_unique_violation, EVENT_TYPES, Event, MAX_RUN_BYTES, PayloadTooLarge, RunNotFound,
                     require_storable, stored_event, event_resource, capture_gap_resource)
from .repositories import RunRepository, run_resource
from .jobs import JobQueue, LeaseLost, cancellation_resource, job_resource
from .metric_labels import resource_gauge
from .reexecutions import (RecordingNotReplayable, ReexecutionError, ReexecutionRequest,
                           create_reexecution, get_reexecution)
from .pagination import CursorCodec
from .quota import CaptureLimits, Throttled, charge_open_bytes, claim_in_flight_slot
from .security import AccessDenied, Unauthenticated, authorize, authorize_job

router = APIRouter(prefix="/v1")


@router.get("/projects")
async def list_projects(request: Request, project_id: UUID | None = None,
                        limit: int = 100, cursor: str | None = None):
    if project_id is None or limit < 1 or limit > 1000:
        return failure(request, 400, "invalid_request")
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if cursor is not None:
        return failure(request, 400, "invalid_cursor")
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT id, name, retention_days, created_at FROM projects WHERE id = :project
        """), {"project": project_id})).mappings().first()
    if row is None:
        return failure(request, 404, "not_found")
    return {"items": [{"id": str(row["id"]), "name": row["name"],
                       "retention_days": row["retention_days"],
                       "created_at": row["created_at"].isoformat()}], "next_cursor": None}


@router.get("/runs")
async def list_runs(request: Request, project_id: UUID | None = None, limit: int = 100,
                    cursor: str | None = None, execution_state: str | None = None,
                    capture_state: str | None = None, checkpoint_label: str | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await list_project_runs(request, project_id, limit, cursor,
                                   execution_state, capture_state, checkpoint_label)


@router.get("/metrics")
async def project_metrics(request: Request, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    engine, error = await scoped(request, project_id, "metrics:read")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        counts = {}
        for resource, table in (("runs", "runs"), ("recordings", "recordings"),
                                ("events", "events"), ("jobs", "jobs")):
            counts[resource] = (await connection.execute(text(
                f"SELECT count(*) FROM {table} WHERE project_id = :project"),
                {"project": project_id})).scalar_one()
    exposition = "# TYPE anvil_resources gauge\n"
    for resource, count in counts.items():
        exposition += resource_gauge(resource=resource, count=count)
    return Response(content=exposition, media_type="text/plain; version=0.0.4")


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_name: str = Field(min_length=1, max_length=256)
    adapter: str = Field(min_length=1, max_length=64)
    adapter_version: str = Field(min_length=1, max_length=64)
    trace_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    started_at: datetime | None = None

    @field_validator("agent_name", "adapter", "adapter_version")
    @classmethod
    def require_storable_text(cls, value):
        require_storable(value)
        return value


class EventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[Event] = Field(min_length=1, max_length=500)


class ArtifactCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=256)
    content_type: str = Field(min_length=1, max_length=128)
    content_base64: str

    @field_validator("name", "content_type")
    @classmethod
    def require_storable_text(cls, value):
        require_storable(value)
        return value

    @field_validator("name")
    @classmethod
    def require_exportable_name(cls, value):
        # A name the archive format cannot hold would make the sealed
        # recording unexportable, so it is refused here rather than at export.
        validate_artifact_name(value)
        return value


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=128)
    retention_days: int | None = Field(default=None, ge=1, le=365)


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1)
    expires_at: datetime | None = None


class ArchiveImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archive_base64: str


class ExportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_artifacts: bool = True
    redaction_profile: str | None = Field(default=None, min_length=1, max_length=128)


class DeletionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_kind: str = Field(pattern=r"^(run|recording|suite)$")
    target_id: UUID


class AgentVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}$")
    entrypoint: str = Field(min_length=1, max_length=512)
    adapter: str = Field(min_length=1, max_length=64)
    adapter_version: str = Field(min_length=1, max_length=64)


def require_idempotency_key(request: Request) -> str | None:
    key = request.headers.get("Idempotency-Key")
    if key is None or re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key) is None:
        return None
    return key


@router.post("/projects/{project_id}/agent-versions", status_code=201)
async def register_agent_version(request: Request, project_id: UUID, payload: AgentVersionCreate):
    engine, error = await scoped(request, project_id, "replay:write")
    if error is not None:
        return error
    key = request.headers.get("Idempotency-Key")
    if key is None or re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key) is None:
        return failure(request, 400, "invalid_request")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": str(project_id) + ":" + key})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": key})).mappings().first()
        if previous is not None:
            if previous["request_hash"] != digest:
                return failure(request, 409, "conflict")
            return previous["response"]
        row = (await connection.execute(text("""
            INSERT INTO agent_versions (id, project_id, image, entrypoint, adapter, adapter_version)
            VALUES (:id, :project, :image, :entrypoint, :adapter, :version)
            ON CONFLICT (project_id, image, entrypoint, adapter, adapter_version)
            DO UPDATE SET image = EXCLUDED.image
            RETURNING id, project_id, image, entrypoint, adapter, adapter_version, created_at
        """), {"id": new_uuid7(), "project": project_id, "image": payload.image,
               "entrypoint": payload.entrypoint, "adapter": payload.adapter,
               "version": payload.adapter_version})).mappings().one()
        result = {**{field: str(value) if isinstance(value, UUID) else value for field, value in row.items()
                     if field != "created_at"}, "created_at": row["created_at"].isoformat()}
        await connection.execute(text("""
            INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
            VALUES (:project, :key, :hash, 201, CAST(:response AS jsonb))
        """), {"project": project_id, "key": key, "hash": digest, "response": json.dumps(result)})
    return result


@router.get("/projects/{project_id}/runs")
async def list_project_runs(request: Request, project_id: UUID, limit: int = 100,
                            cursor: str | None = None, execution_state: str | None = None,
                            capture_state: str | None = None, checkpoint_label: str | None = None):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if limit < 1 or limit > 500 or (execution_state is not None and execution_state not in {
        "running", "succeeded", "failed", "cancelled", "unknown"}) or (
            capture_state is not None and capture_state not in {
                "open", "sealing", "sealed_complete", "sealed_incomplete"}) or (
            checkpoint_label is not None and (not 1 <= len(checkpoint_label) <= 256 or "\x00" in checkpoint_label)):
        return failure(request, 400, "invalid_request")
    secret = getattr(request.app.state, "cursor_secret", None)
    if not secret:
        return failure(request, 503, "not_ready")
    codec = CursorCodec(secret)
    filters = {"execution_state": execution_state or "", "capture_state": capture_state or ""}
    if checkpoint_label is not None:
        # Only when given, so cursors issued before this filter existed stay valid.
        filters["checkpoint_label"] = checkpoint_label
    try:
        if cursor == "":
            return failure(request, 400, "invalid_request")
        after = UUID(codec.decode(cursor, "runs", str(project_id), filters)) if cursor is not None else None
    except ValueError:
        return failure(request, 400, "invalid_request")
    async with project_connection(engine, project_id) as connection:
        rows = (await connection.execute(text("""
            SELECT runs.id, runs.project_id, capture_status, execution_outcome, agent_name,
                   adapter, adapter_version, trace_id, started_at, finished_at, runs.created_at,
                   (SELECT recordings.id FROM recordings
                    WHERE recordings.project_id = runs.project_id AND recordings.run_id = runs.id
                    ORDER BY recordings.created_at DESC, recordings.id DESC LIMIT 1) AS recording_id
            FROM runs WHERE runs.project_id = :project AND (CAST(:after AS uuid) IS NULL OR runs.id < CAST(:after AS uuid))
              AND (CAST(:execution AS text) IS NULL OR execution_outcome = :execution)
              AND (CAST(:capture AS text) IS NULL OR capture_status = :capture)
              AND (CAST(:label AS text) IS NULL OR EXISTS (
                SELECT 1 FROM events
                WHERE events.project_id = runs.project_id AND events.run_id = runs.id
                  AND events.event_type = 'state.checkpoint'
                  AND events.payload @> jsonb_build_object('label', CAST(:label AS text))))
            ORDER BY runs.id DESC LIMIT :limit
        """), {"project": project_id, "after": str(after) if after else None,
               "execution": execution_state, "capture": capture_state, "label": checkpoint_label,
               "limit": limit + 1})).mappings().all()
    items = [run_resource(row) for row in rows[:limit]]
    next_cursor = codec.encode("runs", str(project_id), str(rows[limit - 1]["id"]), filters) if len(rows) > limit else None
    return {"items": items, "next_cursor": next_cursor}


def failure(request: Request, status: int, code: str):
    from .app import problem
    return problem(request, status, code, code.replace("_", " "))


def throttled(request: Request, error: Throttled):
    response = failure(request, 429, "throttled")
    response.headers["Retry-After"] = str(error.retry_after)
    return response


def capture_limits_for(request: Request) -> CaptureLimits:
    return getattr(request.app.state, "capture_limits", None) or CaptureLimits()


async def scoped(request: Request, project_id: UUID, permission: str):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return None, failure(request, 503, "not_ready")
    try:
        await authorize(engine, request, project_id, permission)
    except Unauthenticated:
        response = failure(request, 401, "unauthenticated")
        response.headers["WWW-Authenticate"] = "Bearer"
        return None, response
    except AccessDenied:
        return None, failure(request, 403, "forbidden")
    return engine, None


@router.patch("/projects/{project_id}")
async def update_project(request: Request, project_id: UUID, payload: ProjectUpdate):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    if not payload.model_fields_set or any(getattr(payload, field) is None for field in payload.model_fields_set):
        return failure(request, 400, "invalid_request")
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            UPDATE projects SET name = COALESCE(:name, name), retention_days = COALESCE(:retention, retention_days)
            WHERE id = :project RETURNING id, name, retention_days, created_at
        """), {"name": payload.name, "retention": payload.retention_days,
               "project": project_id})).mappings().first()
    if row is None:
        return failure(request, 404, "not_found")
    return {"id": str(row["id"]), "name": row["name"], "retention_days": row["retention_days"],
            "created_at": row["created_at"].isoformat()}


@router.post("/projects/{project_id}/keys", status_code=201)
async def create_api_key(request: Request, project_id: UUID, payload: ApiKeyCreate):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    idempotency_key = require_idempotency_key(request)
    if idempotency_key is None:
        return failure(request, 400, "invalid_request")
    try:
        validate_scopes(payload.scopes)
    except ValueError:
        return failure(request, 400, "invalid_request")
    if payload.expires_at is not None and (payload.expires_at.tzinfo is None or
                                           payload.expires_at <= datetime.now(payload.expires_at.tzinfo)):
        return failure(request, 400, "invalid_request")
    secret = issue_key()
    key_id = new_uuid7()
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": str(project_id) + ":" + idempotency_key})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": idempotency_key})).mappings().first()
        if previous is not None:
            if previous["request_hash"] != digest:
                return failure(request, 409, "conflict")
            return previous["response"]
        principal = (await connection.execute(text("""
            SELECT principal_id, organization_id FROM api_keys
            WHERE project_id = :project AND key_hash = :hash AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > clock_timestamp())
        """), {"project": project_id,
               "hash": key_hash(bearer_token(request.headers.get("authorization")))})).mappings().first()
        if principal is None:
            return failure(request, 403, "forbidden")
        existing = (await connection.execute(text("""
            SELECT 1 FROM api_keys WHERE project_id = :project AND name = :name
        """), {"project": project_id, "name": payload.name})).first()
        if existing:
            return failure(request, 409, "conflict")
        row = (await connection.execute(text("""
            INSERT INTO api_keys (id, organization_id, project_id, principal_id, name,
                                  key_prefix, key_hash, scopes, expires_at)
            VALUES (:id, :organization, :project, :principal, :name,
                    :prefix, :hash, :scopes, :expires)
            RETURNING created_at
        """), {"id": key_id, "organization": principal["organization_id"],
               "project": project_id, "principal": principal["principal_id"],
               "name": payload.name, "prefix": secret[:16], "hash": key_hash(secret),
               "scopes": payload.scopes, "expires": payload.expires_at})).scalar_one()
        replay = {"id": str(key_id), "name": payload.name, "scopes": payload.scopes,
                  "created_at": row.isoformat()}
        await connection.execute(text("""
            INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
            VALUES (:project, :key, :hash, 201, CAST(:response AS jsonb))
        """), {"project": project_id, "key": idempotency_key, "hash": digest,
               "response": json.dumps(replay)})
    return {**replay, "secret": secret}


@router.delete("/projects/{project_id}/keys/{key_id}", status_code=204)
async def revoke_api_key(request: Request, project_id: UUID, key_id: UUID):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        result = await connection.execute(text("""
            UPDATE api_keys SET revoked_at = COALESCE(revoked_at, clock_timestamp())
            WHERE project_id = :project AND id = :key
        """), {"project": project_id, "key": key_id})
    if result.rowcount == 0:
        return failure(request, 404, "not_found")
    return Response(status_code=204)


@router.post("/projects/{project_id}/runs", status_code=201)
async def open_run(request: Request, project_id: UUID, payload: RunCreate):
    engine, error = await scoped(request, project_id, "capture:write")
    if error is not None:
        return error
    key = request.headers.get("Idempotency-Key")
    if key is None or re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key) is None:
        return failure(request, 400, "invalid_request")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    try:
        run_id, stream_id = await create_run(engine, project_id, idempotency_key=key, request_hash=digest,
                                             **payload.model_dump())
    except CaptureConflict:
        return failure(request, 409, "conflict")
    run = await RunRepository(engine).get(project_id, run_id)
    if run is None:
        # A keyed retry for a run deleted since: the key outlives the run.
        return failure(request, 409, "conflict")
    return run_resource(run, stream_id)


@router.post("/projects/{project_id}/runs/{run_id}/events:batch")
async def ingest_events(request: Request, project_id: UUID, run_id: UUID, payload: EventBatch,
                        delivery: str | None = None):
    engine, error = await scoped(request, project_id, "capture:write")
    if error is not None:
        return error
    streams = {event.stream_id for event in payload.events}
    if len(streams) != 1:
        return failure(request, 400, "invalid_request")
    try:
        # Only "spool" means anything; other values are ignored rather than
        # refused, so a drain from a newer SDK is never rejected for them.
        return await ingest(engine, project_id, run_id, next(iter(streams)), payload.events,
                            capture_limits_for(request), from_spool=delivery == "spool")
    except Throttled as throttle:
        return throttled(request, throttle)
    except RunNotFound:
        return failure(request, 404, "not_found")
    except (Conflict, CaptureConflict):
        return failure(request, 409, "conflict")
    except PayloadTooLarge:
        return failure(request, 413, "payload_too_large")
    except ValueError:
        return failure(request, 400, "invalid_request")


@router.post("/runs/{run_id}/events:batch")
async def ingest_run_events(request: Request, run_id: UUID, payload: EventBatch,
                            project_id: UUID | None = None, delivery: str | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await ingest_events(request, project_id, run_id, payload, delivery)


@router.post("/projects/{project_id}/runs/{run_id}:seal", status_code=202)
async def finish_run(request: Request, project_id: UUID, run_id: UUID, acknowledge_incomplete: bool = False):
    engine, error = await scoped(request, project_id, "capture:write")
    if error is not None:
        return error
    try:
        job_id = await queue_seal(engine, project_id, run_id, acknowledge_incomplete)
    except RunNotFound:
        return failure(request, 404, "not_found")
    except CaptureConflict:
        return failure(request, 409, "conflict")
    job_url = f"/v1/projects/{project_id}/jobs/{job_id}"
    return Response(content=json.dumps({"job_id": str(job_id), "job_url": job_url, "status": "queued"}),
                    media_type="application/json", status_code=202, headers={"Location": job_url})


@router.post("/runs/{run_id}:seal", status_code=202)
async def finish_run_by_id(request: Request, run_id: UUID, project_id: UUID | None = None,
                           acknowledge_incomplete: bool = False):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await finish_run(request, project_id, run_id, acknowledge_incomplete)


@router.post("/projects/{project_id}/runs/{run_id}/artifacts", status_code=201)
async def upload_artifact(request: Request, project_id: UUID, run_id: UUID, payload: ArtifactCreate):
    engine, error = await scoped(request, project_id, "capture:write")
    if error is not None:
        return error
    if len(payload.content_base64) > (MAX_ARTIFACT + 2) // 3 * 4:
        return failure(request, 413, "payload_too_large")
    try:
        contents = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError):
        return failure(request, 400, "invalid_request")
    if len(contents) > MAX_ARTIFACT:
        return failure(request, 413, "payload_too_large")
    digest = hashlib.sha256(contents).hexdigest()
    limits = capture_limits_for(request)
    try:
        async with project_connection(engine, project_id) as connection:
            await claim_in_flight_slot(connection, project_id, limits)
            status = (await connection.execute(text("""
                SELECT capture_status FROM runs WHERE id = :run AND project_id = :project FOR UPDATE
            """), {"run": run_id, "project": project_id})).scalar_one_or_none()
            if status is None:
                return failure(request, 404, "not_found")
            if status != "open":
                return failure(request, 409, "conflict")
            # A retry of a stored artifact adds no bytes, so it is answered
            # before the run cap is applied (the same rule as event retries).
            existing = (await connection.execute(text("""
                SELECT id, run_id, name, media_type, size_bytes, created_at
                FROM artifacts WHERE project_id = :project AND run_id = :run AND sha256_hash = :digest
            """), {"project": project_id, "run": run_id, "digest": digest})).mappings().first()
            if existing:
                if existing["name"] != payload.name or existing["media_type"] != payload.content_type:
                    return failure(request, 409, "conflict")
                row = existing
            else:
                # Names identify artifacts within a recording's archive, so a
                # second artifact cannot take a name the run already uses.
                taken = (await connection.execute(text("""
                    SELECT 1 FROM artifacts
                    WHERE project_id = :project AND run_id = :run AND name = :name
                """), {"project": project_id, "run": run_id, "name": payload.name})).first()
                if taken is not None:
                    return failure(request, 409, "conflict")
                current_bytes = (await connection.execute(text("""
                    SELECT COALESCE((SELECT sum(octet_length(payload::text)) FROM events
                             WHERE project_id = :project AND run_id = :run), 0)
                         + COALESCE((SELECT sum(size_bytes) FROM artifacts
                             WHERE project_id = :project AND run_id = :run), 0)
                """), {"project": project_id, "run": run_id})).scalar_one()
                if current_bytes + len(contents) > MAX_RUN_BYTES:
                    return failure(request, 413, "payload_too_large")
                row = (await connection.execute(text("""
                    INSERT INTO artifacts(id, project_id, run_id, name, media_type, sha256_hash, size_bytes, content)
                    VALUES (:id, :project, :run, :name, :media_type, :digest, :size, :content)
                    RETURNING id, run_id, name, media_type, size_bytes, created_at
                """), {"id": new_uuid7(), "project": project_id, "run": run_id, "name": payload.name,
                       "media_type": payload.content_type, "digest": digest, "size": len(contents),
                       "content": contents})).mappings().one()
                await charge_open_bytes(connection, project_id, run_id, len(contents), limits)
    except Throttled as throttle:
        return throttled(request, throttle)
    return {"id": str(row["id"]), "run_id": str(row["run_id"]), "name": row["name"],
            "content_type": row["media_type"], "size_bytes": row["size_bytes"],
            "sha256": "sha256:" + digest, "created_at": row["created_at"].isoformat()}


@router.post("/runs/{run_id}/artifacts", status_code=201)
async def upload_run_artifact(request: Request, run_id: UUID, payload: ArtifactCreate,
                              project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await upload_artifact(request, project_id, run_id, payload)


@router.get("/projects/{project_id}/recordings/{recording_id}")
async def get_recording(request: Request, project_id: UUID, recording_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT recordings.id, recordings.run_id, recordings.project_id, recordings.sha256_hash,
                   recordings.manifest, recordings.created_at, runs.capture_status
            FROM recordings JOIN runs ON runs.id = recordings.run_id
            WHERE recordings.id = :recording AND recordings.project_id = :project
        """), {"recording": recording_id, "project": project_id})).mappings().first()
        if row is not None:
            await audit.record(connection, project_id, kind="read",
                               reason="recording_read", root_ids=[recording_id],
                               resource_ids=[row["run_id"]])
    if row is None:
        return failure(request, 404, "not_found")
    return {"id": str(row["id"]), "run_id": str(row["run_id"]), "project_id": str(row["project_id"]),
            "capture_state": row["capture_status"], "manifest_hash": "sha256:" + row["sha256_hash"],
            "event_count": row["manifest"]["event_count"], "sealed_at": row["created_at"].isoformat(),
            "replay_eligibility": ("eligible" if row["capture_status"] == "sealed_complete"
                                   and row["manifest"].get("capture_completeness") == "sealed_complete"
                                   and row["manifest"].get("replay_eligibility") == "eligible"
                                   else "ineligible")}


@router.get("/recordings/{recording_id}")
async def get_recording_by_id(request: Request, recording_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await get_recording(request, project_id, recording_id)


@router.get("/projects/{project_id}/recordings/{recording_id}/projection")
async def project_recording(request: Request, project_id: UUID, recording_id: UUID,
                            projection_version: str = "1", before_event_id: UUID | None = None):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if projection_version != "1":
        return failure(request, 400, "invalid_request")
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT run_id, manifest FROM recordings WHERE project_id = :project AND id = :recording
        """), {"project": project_id, "recording": recording_id})).mappings().first()
        if row is None:
            return failure(request, 404, "not_found")
        events = (await connection.execute(text("""
            SELECT event_id, stream_id, sequence, event_type, payload FROM events
            WHERE project_id = :project AND run_id = :run
            ORDER BY stream_id, sequence, event_id
        """), {"project": project_id, "run": row["run_id"]})).mappings().all()
        # Rebuilding state from a recording is replay, not merely reading it.
        await audit.record(connection, project_id, kind="replay",
                           reason="projection_built", root_ids=[recording_id],
                           resource_ids=[row["run_id"]])
    selected = []
    found = before_event_id is None
    for event in events:
        if event["event_id"] == before_event_id:
            found = True
            break
        selected.append({"event_id": str(event["event_id"]), "stream_id": str(event["stream_id"]),
                         "sequence": event["sequence"], "type": event["event_type"],
                         "payload": event["payload"]})
    if not found:
        return failure(request, 400, "invalid_request")
    state = {"events": selected, "capture_completeness": row["manifest"]["capture_completeness"]}
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return {"recording_id": str(recording_id), "projection_version": projection_version,
            "canonical_hash": "sha256:" + hashlib.sha256(canonical).hexdigest(), "state": state}


@router.get("/recordings/{recording_id}/projection")
async def project_recording_by_id(request: Request, recording_id: UUID,
                                  project_id: UUID | None = None, projection_version: str = "1",
                                  before_event_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await project_recording(request, project_id, recording_id,
                                   projection_version, before_event_id)


@router.post("/recordings/{recording_id}/exports", status_code=202)
async def request_recording_export(request: Request, recording_id: UUID,
                                   payload: ExportCreate | None = None,
                                   project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    options = payload or ExportCreate()
    if options.redaction_profile is not None:
        return failure(request, 400, "invalid_request")
    key = request.headers.get("Idempotency-Key")
    if key is None or re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key) is None:
        return failure(request, 400, "invalid_request")
    digest = hashlib.sha256(json.dumps({"recording": str(recording_id),
                                       "include_artifacts": options.include_artifacts},
                                      sort_keys=True).encode()).hexdigest()
    job_id = new_uuid7()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": str(project_id) + ":" + key})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": key})).mappings().first()
        if previous:
            if previous["request_hash"] != digest:
                return failure(request, 409, "conflict")
            job_id = UUID(previous["response"]["job_id"])
        else:
            found = (await connection.execute(text("""
                SELECT 1 FROM recordings WHERE project_id = :project AND id = :recording
            """), {"project": project_id, "recording": recording_id})).scalar_one_or_none()
            if found is None:
                return failure(request, 404, "not_found")
            await connection.execute(text("""
                INSERT INTO jobs(id, project_id, kind) VALUES (:job, :project, 'export')
            """), {"job": job_id, "project": project_id})
            await connection.execute(text("""
                INSERT INTO archive_exports(job_id, project_id, recording_id, include_artifacts)
                VALUES (:job, :project, :recording, :include)
            """), {"job": job_id, "project": project_id, "recording": recording_id,
                   "include": options.include_artifacts})
            await connection.execute(text("""
                INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
                VALUES (:project, :key, :hash, 202, CAST(:response AS jsonb))
            """), {"project": project_id, "key": key, "hash": digest,
                   "response": json.dumps({"job_id": str(job_id)})})
            # Audited in the same transaction as the queued job: an export
            # that exists without an audit row is an unexplained copy.
            await audit.record(connection, project_id, kind="export",
                               reason="export_queued", root_ids=[recording_id],
                               resource_ids=[job_id])
    job_url = f"/v1/projects/{project_id}/jobs/{job_id}"
    return Response(content=json.dumps({"job_id": str(job_id), "job_url": job_url, "status": "queued"}),
                    media_type="application/json", status_code=202, headers={"Location": job_url})


@router.get("/projects/{project_id}/exports/{job_id}/archive")
async def download_recording_export(request: Request, project_id: UUID, job_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        export = (await connection.execute(text("""
            SELECT recording_id, content FROM archive_exports
            WHERE project_id = :project AND job_id = :job AND content IS NOT NULL
        """), {"project": project_id, "job": job_id})).mappings().first()
        if export is None:
            return failure(request, 404, "not_found")
        archive = bytes(export["content"])
        await audit.record(connection, project_id, kind="export",
                           reason="archive_download", root_ids=[export["recording_id"]],
                           resource_ids=[job_id], size_bytes=len(archive))
    return Response(content=archive, media_type="application/vnd.anvil.archive+zip",
                    headers={"Content-Disposition":
                             f'attachment; filename="{export["recording_id"]}.anvil"'})


@router.get("/projects/{project_id}/recordings/{recording_id}/archive")
async def download_recording_archive(request: Request, project_id: UUID, recording_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        recording = (await connection.execute(text("""
            SELECT run_id, manifest, sha256_hash FROM recordings
            WHERE id = :recording AND project_id = :project
        """), {"recording": recording_id, "project": project_id})).mappings().first()
        if recording is None:
            return failure(request, 404, "not_found")
        events = (await connection.execute(text("""
            SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
                   occurred_at, trace_id, span_id, parent_event_ids, invocation_id, payload, replay_safe
            FROM events WHERE project_id = :project AND run_id = :run
            ORDER BY stream_id, sequence
        """), {"project": project_id, "run": recording["run_id"]})).mappings().all()
        artifacts = (await connection.execute(text("""
            SELECT name, content FROM artifacts WHERE project_id = :project AND run_id = :run
            ORDER BY id
        """), {"project": project_id, "run": recording["run_id"]})).mappings().all()
    payload = {"schema_version": "1", "run_id": str(recording["run_id"]),
               "manifest": recording["manifest"], "manifest_sha256": recording["sha256_hash"],
               "events": [stored_event(event) for event in events]}
    payload["events_sha256"] = hashlib.sha256(json.dumps(payload["events"], sort_keys=True,
                                                  separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    try:
        archive = export_bundle(str(recording_id), {artifact["name"]: bytes(artifact["content"])
                                                    for artifact in artifacts}, payload)
    except ValueError:
        return failure(request, 413, "payload_too_large")
    async with project_connection(engine, project_id) as connection:
        await audit.record(connection, project_id, kind="export",
                           reason="archive_download", root_ids=[recording_id],
                           resource_ids=[recording["run_id"]], size_bytes=len(archive))
    return Response(content=archive, media_type="application/vnd.anvil.archive+zip",
                    headers={"Content-Disposition": f'attachment; filename="{recording_id}.anvil"'})


def imported_run_metadata(events) -> dict:
    """Run columns an archive carries in its events, so an import keeps them.

    The earliest run.started event names the agent, adapter and trace and
    gives the start time; the latest event gives the end time. A payload value
    that is not a non-empty string is left out rather than stored.
    """
    first = min((event for event in events if event.type == "run.started"),
                key=lambda event: event.occurred_at, default=None)
    payload = first.payload if first is not None else {}

    def text_field(name):
        value = payload.get(name)
        return value if isinstance(value, str) and value else None

    return {"agent_name": text_field("agent_name"), "adapter": text_field("adapter"),
            "adapter_version": text_field("adapter_version"),
            "trace_id": first.trace_id if first is not None else None,
            "started_at": first.occurred_at if first is not None else None,
            "finished_at": max((event.occurred_at for event in events), default=None)}


@router.post("/projects/{project_id}/imports:verified", status_code=201)
async def import_verified_recording(request: Request, project_id: UUID, payload: ArchiveImport):
    engine, error = await scoped(request, project_id, "replay:write")
    if error is not None:
        return error
    key = request.headers.get("Idempotency-Key")
    if key is not None and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key) is None:
        return failure(request, 400, "invalid_request")
    if len(payload.archive_base64) > (MAX_BUNDLE + 2) // 3 * 4:
        return failure(request, 413, "payload_too_large")
    try:
        archive = base64.b64decode(payload.archive_base64, validate=True)
        recording, events, artifacts = verify_importable_recording(archive)
    except (ValueError, binascii.Error, OSError, KeyError, TypeError):
        return failure(request, 400, "invalid_request")
    if recording["manifest"]["project_id"] != str(project_id):
        return failure(request, 403, "forbidden")
    run_id = UUID(recording["run_id"])
    recording_id = new_uuid7()
    if (recording["manifest"]["capture_completeness"] != "sealed_complete" or
            recording["manifest"]["replay_eligibility"] != "eligible"):
        return failure(request, 409, "conflict")
    digest = hashlib.sha256(archive).hexdigest()
    try:
        async with project_connection(engine, project_id) as connection:
            if key is not None:
                await connection.execute(text("""
                    SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
                """), {"lock": str(project_id) + ":" + key})
                previous = (await connection.execute(text("""
                    SELECT request_hash, response FROM idempotency_keys
                    WHERE project_id = :project AND key = :key
                """), {"project": project_id, "key": key})).mappings().first()
                if previous is not None:
                    if previous["request_hash"] != digest:
                        return failure(request, 409, "conflict")
                    return previous["response"]
            existing = (await connection.execute(text("""
                SELECT id FROM runs WHERE id = :run AND project_id = :project
            """), {"run": run_id, "project": project_id})).scalar_one_or_none()
            if existing is not None:
                return failure(request, 409, "conflict")
            for name, contents in artifacts.items():
                existing_artifact = (await connection.execute(text("""
                    SELECT 1 FROM artifacts
                    WHERE project_id = :project AND run_id = :run AND sha256_hash = :hash
                """), {"project": project_id, "run": run_id,
                       "hash": hashlib.sha256(contents).hexdigest()})).first()
                if existing_artifact is not None:
                    return failure(request, 409, "conflict")
            await connection.execute(text("""
                INSERT INTO runs (id, project_id, capture_status, execution_outcome, agent_name,
                                  adapter, adapter_version, trace_id, started_at, finished_at)
                VALUES (:run, :project, :capture, :outcome, :agent_name,
                        :adapter, :adapter_version, :trace_id, :started_at, :finished_at)
            """), {"run": run_id, "project": project_id,
                   "capture": recording["manifest"]["capture_completeness"],
                   "outcome": recording["manifest"]["execution_outcome"],
                   **imported_run_metadata(events)})
            streams = sorted({event.stream_id for event in events})
            for stream_id in streams:
                sequence = max(event.sequence for event in events if event.stream_id == stream_id) + 1
                await connection.execute(text("""
                    INSERT INTO run_streams(id, run_id, project_id, name, next_sequence)
                    VALUES (:stream, :run, :project, :name, :sequence)
                """), {"stream": stream_id, "run": run_id, "project": project_id,
                       "name": str(stream_id), "sequence": sequence})
            from .events import event_hash
            for event in events:
                await connection.execute(text("""
                    INSERT INTO events(event_id, project_id, run_id, stream_id, sequence,
                        schema_version, event_type, occurred_at, trace_id, span_id,
                        parent_event_ids, invocation_id, payload, content_hash, replay_safe)
                    VALUES (:event, :project, :run, :stream, :sequence,
                        '1', :type, :occurred_at, :trace_id, :span_id,
                        CAST(:parents AS jsonb), :invocation, CAST(:payload AS jsonb), :hash, :safe)
                """), {"event": event.event_id, "project": project_id, "run": run_id,
                       "stream": event.stream_id, "sequence": event.sequence, "type": event.type,
                       "occurred_at": event.occurred_at, "trace_id": event.trace_id,
                       "span_id": event.span_id, "parents": json.dumps([str(p) for p in event.parent_event_ids]),
                       "invocation": event.invocation_id, "payload": json.dumps(event.payload),
                       "hash": event_hash(event), "safe": event.replay_safe})
            for name, contents in artifacts.items():
                await connection.execute(text("""
                    INSERT INTO artifacts(id, project_id, run_id, name, media_type,
                                          sha256_hash, size_bytes, content)
                    VALUES (:id, :project, :run, :name, 'application/octet-stream',
                            :hash, :size, :content)
                """), {"id": new_uuid7(), "project": project_id, "run": run_id,
                       "name": name, "hash": hashlib.sha256(contents).hexdigest(),
                       "size": len(contents), "content": contents})
            await connection.execute(text("""
                INSERT INTO recordings(id, project_id, run_id, schema_version, manifest, sha256_hash)
                VALUES (:id, :project, :run, :schema, CAST(:manifest AS jsonb), :hash)
            """), {"id": recording_id, "project": project_id, "run": run_id,
                   "schema": recording["manifest"]["schema_version"],
                   "manifest": json.dumps(recording["manifest"]), "hash": recording["manifest_sha256"]})
            result = {"recording_id": str(recording_id), "run_id": str(run_id), "status": "imported"}
            if key is not None:
                await connection.execute(text("""
                    INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
                    VALUES (:project, :key, :hash, 201, CAST(:response AS jsonb))
                """), {"project": project_id, "key": key, "hash": digest,
                       "response": json.dumps(result)})
    except IntegrityError as error:
        # A run, stream or event identifier another project already uses is
        # invisible to the lookups above, so it surfaces here, as a conflict.
        if is_unique_violation(error):
            return failure(request, 409, "conflict")
        raise
    return result


@router.get("/projects/{project_id}/runs/{run_id}/events")
async def list_events(request: Request, project_id: UUID, run_id: UUID, limit: int = 100,
                      cursor: str | None = None, stream_id: UUID | None = None,
                      type: str | None = None):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if limit < 1 or limit > 500 or (
            type is not None and type != "" and type not in EVENT_TYPES):
        return failure(request, 400, "invalid_request")
    secret = getattr(request.app.state, "cursor_secret", None)
    if secret is None:
        return failure(request, 503, "not_ready")
    codec = CursorCodec(secret)
    filters = {"run": str(run_id), "stream": str(stream_id) if stream_id else "", "type": type}
    try:
        if cursor == "":
            return failure(request, 400, "invalid_request")
        after = (json.loads(codec.decode(cursor, "events", str(project_id), filters))
                 if cursor is not None else None)
        position = event_cursor_position(after) if after is not None else None
    except (ValueError, TypeError):
        return failure(request, 400, "invalid_cursor")
    async with project_connection(engine, project_id) as connection:
        run_exists = (await connection.execute(text("""
            SELECT 1 FROM runs WHERE project_id = :project AND id = :run
        """), {"project": project_id, "run": run_id})).scalar_one_or_none()
        if run_exists is None:
            return failure(request, 404, "not_found")
        rows = (await connection.execute(text("""
            SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
                   occurred_at, trace_id, span_id, parent_event_ids, invocation_id, payload, replay_safe
            FROM events
            WHERE project_id = :project AND run_id = :run
              AND (CAST(:filter_stream AS uuid) IS NULL OR stream_id = CAST(:filter_stream AS uuid))
              AND (CAST(:filter_type AS text) IS NULL OR event_type = :filter_type)
              AND (:first OR (stream_id, sequence, event_id) >
                   (CAST(:stream AS uuid), :sequence, CAST(:event AS uuid)))
            ORDER BY stream_id, sequence, event_id LIMIT :limit
        """), {"project": project_id, "run": run_id, "first": position is None,
               "stream": position[0] if position else None,
               "sequence": position[1] if position else -1,
               "event": position[2] if position else None, "limit": limit + 1,
               "filter_stream": str(stream_id) if stream_id else None,
               "filter_type": type})).mappings().all()
    items = [event_resource(row) for row in rows[:limit]]
    next_cursor = codec.encode("events", str(project_id), json.dumps([
        str(rows[limit - 1]["stream_id"]), rows[limit - 1]["sequence"], str(rows[limit - 1]["event_id"])]),
                               filters) if len(rows) > limit else None
    return {"items": items, "next_cursor": next_cursor}


def event_cursor_position(after: object) -> list[str | int]:
    if (not isinstance(after, list) or len(after) != 3
            or not isinstance(after[1], int) or isinstance(after[1], bool)
            or after[1] < 0 or after[1] > 2**63 - 1):
        raise ValueError("Invalid cursor position")
    return [str(UUID(after[0])), after[1], str(UUID(after[2]))]


@router.get("/runs/{run_id}/events")
async def list_run_events(request: Request, run_id: UUID, project_id: UUID | None = None,
                          limit: int = 100, cursor: str | None = None,
                          stream_id: UUID | None = None, type: str | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await list_events(request, project_id, run_id, limit, cursor, stream_id, type)


@router.get("/projects/{project_id}/runs/{run_id}/capture-gaps")
async def list_capture_gaps(request: Request, project_id: UUID, run_id: UUID, limit: int = 100,
                            cursor: str | None = None):
    """A run's capture gaps, each with the spool delivery evidence of its stream (#514).

    Read-only reporting: no gap is resolved, hidden or changed, and the run's
    capture status, seal and replay eligibility do not depend on it.
    """
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if limit < 1 or limit > 500:
        return failure(request, 400, "invalid_request")
    secret = getattr(request.app.state, "cursor_secret", None)
    if secret is None:
        return failure(request, 503, "not_ready")
    codec, filters = CursorCodec(secret), {"run": str(run_id)}
    try:
        if cursor == "":
            return failure(request, 400, "invalid_request")
        after = (json.loads(codec.decode(cursor, "capture-gaps", str(project_id), filters))
                 if cursor is not None else None)
        position = event_cursor_position(after) if after is not None else None
    except (ValueError, TypeError):
        return failure(request, 400, "invalid_cursor")
    async with project_connection(engine, project_id) as connection:
        run_exists = (await connection.execute(text("""
            SELECT 1 FROM runs WHERE project_id = :project AND id = :run
        """), {"project": project_id, "run": run_id})).scalar_one_or_none()
        if run_exists is None:
            return failure(request, 404, "not_found")
        rows = (await connection.execute(text("""
            WITH spooled AS (
                SELECT stream_id, count(*) AS delivered FROM events
                WHERE project_id = :project AND run_id = :run AND delivered_from_spool
                  AND event_type <> 'capture.gap'
                GROUP BY stream_id)
            SELECT gap.event_id, gap.stream_id, gap.sequence, gap.payload,
                   COALESCE(spooled.delivered, 0) AS recovery_evidence_events
            FROM events gap LEFT JOIN spooled ON spooled.stream_id = gap.stream_id
            WHERE gap.project_id = :project AND gap.run_id = :run AND gap.event_type = 'capture.gap'
              AND (:first OR (gap.stream_id, gap.sequence, gap.event_id) >
                   (CAST(:stream AS uuid), :sequence, CAST(:event AS uuid)))
            ORDER BY gap.stream_id, gap.sequence, gap.event_id LIMIT :limit
        """), {"project": project_id, "run": run_id, "first": position is None,
               "stream": position[0] if position else None,
               "sequence": position[1] if position else -1,
               "event": position[2] if position else None, "limit": limit + 1})).mappings().all()
    last = rows[limit - 1] if len(rows) > limit else None
    return {"items": [capture_gap_resource(row) for row in rows[:limit]],
            "next_cursor": codec.encode("capture-gaps", str(project_id), json.dumps(
                [str(last["stream_id"]), last["sequence"], str(last["event_id"])]), filters)
            if last is not None else None}


@router.get("/runs/{run_id}/capture-gaps")
async def list_run_capture_gaps(request: Request, run_id: UUID, project_id: UUID | None = None,
                                limit: int = 100, cursor: str | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await list_capture_gaps(request, project_id, run_id, limit, cursor)


@router.get("/projects/{project_id}/runs/{run_id}/watch")
async def watch_run(request: Request, project_id: UUID, run_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    resume_id = request.headers.get("Last-Event-ID")
    try:
        resume_uuid = UUID(resume_id) if resume_id is not None else None
        if resume_uuid is not None and resume_uuid.version != 7:
            raise ValueError("Invalid resume event identity")
    except ValueError:
        return failure(request, 400, "invalid_request")
    async with project_connection(engine, project_id) as connection:
        exists = (await connection.execute(text("""
            SELECT 1 FROM runs WHERE id = :run AND project_id = :project
        """), {"run": run_id, "project": project_id})).scalar_one_or_none()
        if exists is None:
            return failure(request, 404, "not_found")
        position = None
        if resume_uuid:
            position = (await connection.execute(text("""
                SELECT created_at, event_id FROM events
                WHERE project_id = :project AND run_id = :run AND event_id = :event
            """), {"project": project_id, "run": run_id, "event": resume_uuid})).mappings().first()
            if position is None:
                return failure(request, 409, "resume_unavailable")

    async def frames():
        current = (position["created_at"], position["event_id"]) if position else None
        while not await request.is_disconnected():
            try:
                await authorize(engine, request, project_id, "runs:read")
            except AccessDenied:
                break
            async with project_connection(engine, project_id) as connection:
                rows = (await connection.execute(text("""
                    SELECT event_id, created_at, event_type, payload FROM events
                    WHERE project_id = :project AND run_id = :run
                      AND (:first OR (created_at, event_id) >
                           (CAST(:created AS timestamptz), CAST(:event AS uuid)))
                    ORDER BY created_at, event_id LIMIT 500
                """), {"project": project_id, "run": run_id, "first": current is None,
                       "created": current[0] if current else None,
                       "event": current[1] if current else None})).mappings().all()
                sealed = (await connection.execute(text("""
                    SELECT capture_status != 'open' FROM runs
                    WHERE project_id = :project AND id = :run
                """), {"project": project_id, "run": run_id})).scalar_one()
            for row in rows:
                current = (row["created_at"], row["event_id"])
                yield f'id: {row["event_id"]}\nevent: {row["event_type"]}\ndata: {json.dumps(row["payload"])}\n\n'
            if sealed and not rows:
                break
            if not rows:
                yield ': keepalive\n\n'
                await asyncio.sleep(2)

    return StreamingResponse(frames(), media_type="text/event-stream")


@router.get("/runs/{run_id}/watch")
async def watch_run_by_id(request: Request, run_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await watch_run(request, project_id, run_id)


@router.get("/projects/{project_id}/jobs/{job_id}")
async def get_job(request: Request, project_id: UUID, job_id: UUID):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return failure(request, 503, "not_ready")
    result = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    try:
        await authorize_job(engine, request, project_id, result["kind"] if result else None)
    except Unauthenticated:
        response = failure(request, 401, "unauthenticated")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    except AccessDenied:
        return failure(request, 403, "forbidden")
    return job_resource(result) if result else failure(request, 404, "not_found")


@router.get("/jobs/{job_id}")
async def get_job_by_id(request: Request, job_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await get_job(request, project_id, job_id)


@router.post("/projects/{project_id}/jobs/{job_id}:cancel")
async def cancel_job(request: Request, project_id: UUID, job_id: UUID):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    try:
        result = await JobQueue(engine, timedelta(seconds=30)).cancel(project_id, job_id)
    except LeaseLost:
        return failure(request, 409, "conflict")
    return cancellation_resource(result) if result else failure(request, 404, "not_found")


@router.post("/jobs/{job_id}:cancel")
async def cancel_job_by_id(request: Request, job_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await cancel_job(request, project_id, job_id)


@router.post("/projects/{project_id}/deletions", status_code=202)
async def request_deletion(request: Request, project_id: UUID, payload: DeletionCreate):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    idempotency_key = require_idempotency_key(request)
    if idempotency_key is None:
        return failure(request, 400, "invalid_request")
    table = {"run": "runs", "recording": "recordings", "suite": "suites"}[payload.target_kind]
    deletion_id, job_id = new_uuid7(), new_uuid7()
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": str(project_id) + ":" + idempotency_key})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": idempotency_key})).mappings().first()
        if previous is not None:
            if previous["request_hash"] != digest:
                return failure(request, 409, "conflict")
            return deletion_accepted(previous["response"])
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": f"deletion:{project_id}:{payload.target_kind}:{payload.target_id}"})
        exists = (await connection.execute(text(f"""
            SELECT id FROM {table} WHERE project_id = :project AND id = :target
        """), {"project": project_id, "target": payload.target_id})).scalar_one_or_none()
        if exists is None:
            return failure(request, 404, "not_found")
        existing = (await connection.execute(text("""
            SELECT deletion_requests.id, deletion_requests.job_id, jobs.status
            FROM deletion_requests JOIN jobs
              ON jobs.project_id = deletion_requests.project_id
             AND jobs.id = deletion_requests.job_id
            WHERE deletion_requests.project_id = :project
              AND deletion_requests.target_kind = :kind AND deletion_requests.target_id = :target
        """), {"project": project_id, "kind": payload.target_kind,
               "target": payload.target_id})).mappings().first()
        status = "queued"
        if existing and existing["status"] in ("queued", "running"):
            # A job that may still delete the target is the deletion; a second
            # one would race it. A queued one now answers to this user request,
            # which a retention hold does not stop.
            deletion_id, job_id, status = existing["id"], existing["job_id"], existing["status"]
            if status == "queued":
                await connection.execute(text("""
                    UPDATE deletion_requests SET reason = 'user_request'
                    WHERE project_id = :project AND id = :id
                """), {"project": project_id, "id": deletion_id})
        elif existing:
            # The target still exists, so the earlier job ended without deleting
            # it: cancelled, failed, or skipped for a retention hold. The one
            # request row per target is pointed at a new job, and the old job
            # no longer finds a request to act on.
            deletion_id = existing["id"]
            await connection.execute(text("""
                INSERT INTO jobs(id, project_id, kind) VALUES (:job, :project, 'deletion')
            """), {"job": job_id, "project": project_id})
            await connection.execute(text("""
                UPDATE deletion_requests
                SET job_id = :job, reason = 'user_request'
                WHERE project_id = :project AND id = :id
            """), {"job": job_id, "project": project_id, "id": deletion_id})
        else:
            await connection.execute(text("""
                INSERT INTO jobs(id, project_id, kind) VALUES (:job, :project, 'deletion')
            """), {"job": job_id, "project": project_id})
            await connection.execute(text("""
                INSERT INTO deletion_requests(id, project_id, target_kind, target_id, job_id)
                VALUES (:id, :project, :kind, :target, :job)
            """), {"id": deletion_id, "project": project_id, "kind": payload.target_kind,
                   "target": payload.target_id, "job": job_id})
        response = {"job_id": str(job_id), "job_url": f"/v1/projects/{project_id}/jobs/{job_id}",
                    "status": status, "deletion_id": str(deletion_id)}
        await connection.execute(text("""
            INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
            VALUES (:project, :key, :hash, 202, CAST(:response AS jsonb))
        """), {"project": project_id, "key": idempotency_key, "hash": digest,
               "response": json.dumps(response)})
    return deletion_accepted(response)


def deletion_accepted(body: dict) -> Response:
    return Response(content=json.dumps(body), media_type="application/json", status_code=202,
                    headers={"Location": body["job_url"]})


@router.get("/projects/{project_id}/deletions/{deletion_id}")
async def get_deletion(request: Request, project_id: UUID, deletion_id: UUID):
    engine, error = await scoped(request, project_id, "admin")
    if error is not None:
        return error
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT deletion_requests.id, deletion_requests.project_id, target_kind, target_id,
                   audit_event_id, deletion_requests.created_at, jobs.status
            FROM deletion_requests JOIN jobs ON jobs.id = deletion_requests.job_id
            WHERE deletion_requests.id = :id AND deletion_requests.project_id = :project
        """), {"id": deletion_id, "project": project_id})).mappings().first()
    if row is None:
        return failure(request, 404, "not_found")
    return {"id": str(row["id"]), "project_id": str(row["project_id"]),
            "target_kind": row["target_kind"], "target_id": str(row["target_id"]),
            "status": row["status"], "audit_event_id": str(row["audit_event_id"]) if row["audit_event_id"] else None,
            "created_at": row["created_at"].isoformat()}


@router.get("/deletions/{deletion_id}")
async def get_deletion_by_id(request: Request, deletion_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await get_deletion(request, project_id, deletion_id)


class ComparisonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseline_recording_id: UUID
    candidate_run_id: UUID
    judge: str | None = Field(default=None, min_length=1, max_length=64)


@router.post("/projects/{project_id}/comparisons", status_code=202)
async def create_comparison_job(request: Request, project_id: UUID, payload: ComparisonCreate):
    """Queue a comparison. Asynchronous: poll the returned job.

    Comparison is a pure read of two recordings. It queues no execution and
    reaches no provider, so ``replay:write`` here authorizes creating the job
    record, not running an agent.
    """
    engine, error = await scoped(request, project_id, "replay:write")
    if error is not None:
        return error
    key = require_idempotency_key(request)
    if key is None:
        return failure(request, 400, "invalid_request")
    digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    # The key check, the comparison and the stored key share one transaction
    # under the key's advisory lock, so concurrent retries queue exactly one
    # comparison and every one of them answers with its job.
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": str(project_id) + ":" + key})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": key})).mappings().first()
        if previous is not None:
            # A replay of the same request returns the original job rather
            # than queueing a second comparison of the same two runs.
            if previous["request_hash"] != digest:
                return failure(request, 409, "conflict")
            return _accepted_comparison(project_id, previous["response"])
        try:
            queued = await queue_comparison(
                connection, project_id,
                baseline_recording_id=payload.baseline_recording_id,
                candidate_run_id=payload.candidate_run_id,
                judge_profile=payload.judge)
        except ComparisonError:
            return failure(request, 404, "not_found")
        result = {"job_id": str(queued["job_id"]),
                  "job_url": f"/v1/projects/{project_id}/jobs/{queued['job_id']}",
                  "status": queued["status"],
                  "comparison_id": str(queued["comparison_id"])}
        await connection.execute(text("""
            INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
            VALUES (:project, :key, :hash, 202, CAST(:response AS jsonb))
        """), {"project": project_id, "key": key, "hash": digest,
               "response": json.dumps(result)})
        # A comparison re-derives behaviour from a sealed recording, so it is
        # audited as replay even though it executes no production tool.
        await audit.record(connection, project_id, kind="replay",
                           reason="comparison_queued",
                           root_ids=[payload.baseline_recording_id],
                           resource_ids=[payload.candidate_run_id,
                                         UUID(result["comparison_id"])])
    return _accepted_comparison(project_id, result)


def _accepted_comparison(project_id: UUID, record: dict) -> JSONResponse:
    """Return the published `JobAccepted` body, with the comparison in Location.

    `JobAccepted` forbids additional properties, so the new comparison's id
    cannot ride along in the body. It is still what the caller needs next, so
    it is advertised in `Location`, which is where a 202 conventionally says
    where the created resource will be. The stored idempotency record keeps
    the id so a replay produces the identical response.
    """
    return JSONResponse(
        status_code=202,
        content={key: record[key] for key in ("job_id", "job_url", "status")},
        headers={"Location":
                 f"/v1/projects/{project_id}/comparisons/{record['comparison_id']}"})


@router.post("/projects/{project_id}/reexecutions", status_code=202)
async def create_reexecution_job(request: Request, project_id: UUID, payload: ReexecutionRequest):
    """Queue a recorded re-execution in the isolated runner. Poll the returned job."""
    engine, error = await scoped(request, project_id, "replay:write")
    if error is not None:
        return error
    key = require_idempotency_key(request)
    if key is None or payload.unsupported():
        return failure(request, 400, "invalid_request")
    try:
        accepted = await create_reexecution(engine, project_id, payload, key)
    except RecordingNotReplayable:
        return failure(request, 409, "conflict")
    except ReexecutionError:
        return failure(request, 404, "not_found")
    if accepted is None:
        return failure(request, 409, "conflict")
    return JSONResponse(
        status_code=202, content={field: accepted[field] for field in ("job_id", "job_url", "status")},
        headers={"Location": f"/v1/projects/{project_id}/reexecutions/{accepted['reexecution_id']}"})


@router.post("/reexecutions", status_code=202)
async def create_reexecution_by_project(request: Request, payload: ReexecutionRequest,
                                        project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await create_reexecution_job(request, project_id, payload)


@router.get("/projects/{project_id}/reexecutions/{reexecution_id}")
async def read_reexecution(request: Request, project_id: UUID, reexecution_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    result = await get_reexecution(engine, project_id, reexecution_id)
    return result if result else failure(request, 404, "not_found")


@router.get("/reexecutions/{reexecution_id}")
async def read_reexecution_by_id(request: Request, reexecution_id: UUID,
                                 project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await read_reexecution(request, project_id, reexecution_id)


@router.post("/comparisons", status_code=202)
async def create_comparison_by_project(request: Request, payload: ComparisonCreate,
                                       project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await create_comparison_job(request, project_id, payload)


@router.get("/projects/{project_id}/comparisons/{comparison_id}")
async def read_comparison(request: Request, project_id: UUID, comparison_id: UUID):
    """Return the comparison summary with its three independent statuses."""
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    result = await get_comparison(engine, project_id, comparison_id)
    return result if result else failure(request, 404, "not_found")


@router.get("/comparisons/{comparison_id}")
async def read_comparison_by_id(request: Request, comparison_id: UUID,
                                project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await read_comparison(request, project_id, comparison_id)


@router.get("/projects/{project_id}/comparisons/{comparison_id}/report")
async def read_comparison_report(request: Request, project_id: UUID, comparison_id: UUID):
    """Return the versioned JSON report, once the job has produced one."""
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    report = await get_report(engine, project_id, comparison_id)
    return report if report else failure(request, 404, "not_found")


@router.get("/projects/{project_id}/comparisons/{comparison_id}/divergences")
async def list_comparison_divergences(request: Request, project_id: UUID, comparison_id: UUID,
                                      limit: int = 100, cursor: str | None = None,
                                      category: str | None = None):
    """Return one stable page of findings.

    Pages are cut on the detector's ordinal, which is deterministic, so a
    cursor stays valid without the comparison being recomputed.
    """
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if limit < 1 or limit > 500 or (category is not None and category not in DIVERGENCE_CATEGORIES):
        return failure(request, 400, "invalid_request")
    secret = getattr(request.app.state, "cursor_secret", None)
    if not secret:
        return failure(request, 503, "not_ready")
    codec = CursorCodec(secret)
    filters = {"category": category or "", "comparison": str(comparison_id)}
    try:
        if cursor == "":
            return failure(request, 400, "invalid_request")
        after = (int(codec.decode(cursor, "divergences", str(project_id), filters))
                 if cursor is not None else None)
    except ValueError:
        return failure(request, 400, "invalid_request")
    page = await list_divergences(engine, project_id, comparison_id,
                                  after_ordinal=after, limit=limit, category=category)
    if page is None:
        return failure(request, 404, "not_found")
    items, next_ordinal = page
    next_cursor = (codec.encode("divergences", str(project_id), str(next_ordinal), filters)
                   if next_ordinal is not None else None)
    return {"items": items, "next_cursor": next_cursor}


@router.get("/comparisons/{comparison_id}/divergences")
async def list_divergences_by_id(request: Request, comparison_id: UUID,
                                 project_id: UUID | None = None, limit: int = 100,
                                 cursor: str | None = None, category: str | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await list_comparison_divergences(request, project_id, comparison_id,
                                             limit, cursor, category)
