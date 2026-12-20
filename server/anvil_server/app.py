"""Fail-closed Python API with project-scoped PostgreSQL capture routes."""

from __future__ import annotations

import asyncio
import gc
import uuid
import os
import json
import logging
import re
from collections import OrderedDict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from starlette.types import ASGIApp, Receive, Scope, Send
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError

from .database import engine_for, project_connection
from .secret_files import deployment_secret
from .oidc_config import oidc_settings
from .quota import capture_limits
from .http_security import SecurityMiddleware
from .bundles import MAX_BUNDLE
from .canonical import NO_CANONICAL_FORM, CanonicalizationError
from .playback import (
    PROJECTION_VERSION,
    SUPPORTED_PROJECTION_VERSIONS,
    PlaybackError,
    ProjectionIndex,
    projection_hash,
)
from .repositories import EventRepository, RunRepository, run_resource
from .security import AccessDenied, Unauthenticated, authorize, bearer_token
from .routes import router
from .fault_routes import router as fault_router
from .suite_routes import router as suite_router
from .policy_replay_routes import router as policy_replay_router
from .streaming import StreamingError, reconstruct_streams

#: Recorded playback is a pure read. These labels are returned on every
#: playback response so a client can prove which execution mode produced it.
PLAYBACK_MODE = {
    "mode": "recorded_playback",
    "executes_agent_code": False,
    "executes_tools": False,
    "contacts_model_provider": False,
    "schedules_jobs": False,
}


class Problem(BaseModel):
    type: str = "about:blank"
    title: str
    status: int
    detail: str
    code: str
    request_id: str


# Every migration the API needs, in order. tests/test_migration_order.py keeps
# it equal to scripts/apply_migrations.py, and readiness fails until all of
# them are recorded in schema_migrations.
REQUIRED_MIGRATIONS = (
    "0001_core",
    "0002_authorization",
    "0002_jobs",
    "0002_administration",
    "0003_run_metadata",
    "0004_seal_jobs",
    "0005_agent_versions",
    "0006_archive_jobs",
    "0007_comparisons",
    "0008_privacy_deletion",
    "0008_attempt_evidence",
    "0009_fault_reports",
    "0010_background_jobs",
    "0011_capture_quota",
    "0012_scrub_key_secrets",
    "0013_reexecutions",
    "0014_suites",
    "0015_artifact_run_scope",
    "0016_project_rls",
    "0017_open_capture_index",
    "0018_retention_index",
    "0019_spool_delivery",
    "0020_hot_capture_bytes",
)


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    retention_days: int | None = Field(default=None, ge=1, le=365)


_startup_heap_frozen = False


def _freeze_startup_heap() -> None:
    """Exempt everything built at import from later garbage collections.

    Modules, routes and schemas live as long as the process, yet a full
    collection walks all of them. The first large read after a start, such as a
    cold seek that loads a 10k-event recording, set one off, and it cost that
    seek 60 to 90 ms (#477). Garbage is collected first so none is kept, and
    only once per process: a later startup in the same process (tests) would
    only pay the collection again.
    """
    global _startup_heap_frozen
    if not _startup_heap_frozen:
        gc.collect()
        gc.freeze()
        _startup_heap_frozen = True


@asynccontextmanager
async def lifespan(application: FastAPI):
    database_url = os.getenv("ANVIL_DATABASE_URL")
    application.state.engine = engine_for(database_url) if database_url else None
    cursor_secret = deployment_secret("ANVIL_CURSOR_SECRET")
    application.state.cursor_secret = cursor_secret.encode() if cursor_secret and len(cursor_secret) >= 16 else None
    application.state.oidc = oidc_settings()
    application.state.capture_limits = capture_limits()
    _freeze_startup_heap()
    try:
        yield
    finally:
        if application.state.engine is not None:
            await application.state.engine.dispose()


app = FastAPI(title="Anvil API", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.include_router(fault_router)
app.include_router(suite_router)
app.include_router(policy_replay_router)


_IMPORT_ROUTE = re.compile(
    r"/v1/projects/[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    r"/imports:verified")
_BEARER = re.compile(rb"[Bb][Ee][Aa][Rr][Ee][Rr] +\S")


def _carries_bearer(headers: dict[bytes, bytes]) -> bool:
    return _BEARER.match(headers.get(b"authorization", b"")) is not None


class BodyLimitMiddleware:
    def __init__(self, application: ASGIApp):
        self.application = application

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.application(scope, receive, send)
        path = scope.get("path", "")
        headers = dict(scope.get("headers", []))
        # The import allowance is ~85 MiB of buffered body, so it is granted
        # only on the import route itself and only to a request that carries
        # a credential; anything else is held to the default before it is read.
        if _IMPORT_ROUTE.fullmatch(path) and _carries_bearer(headers):
            max_body = ((MAX_BUNDLE + 2) // 3) * 4 + 4096
        elif path.endswith("/artifacts"):
            max_body = 12 * 1024 * 1024
        else:
            max_body = 4 * 1024 * 1024
        content_length = headers.get(b"content-length", b"")
        if content_length.isdigit() and int(content_length) > max_body:
            await self._reject(send, scope)
            return
        total = 0
        chunks = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > max_body:
                    await self._reject(send, scope)
                    return
            chunks.append(message)
            if message["type"] == "http.disconnect" or not message.get("more_body", False):
                break

        async def replay_receive():
            if chunks:
                return chunks.pop(0)
            return await receive()

        await self.application(scope, replay_receive, send)

    @staticmethod
    async def _reject(send: Send, scope: Scope):
        request_id = scope.setdefault("state", {}).get("request_id") or str(uuid.uuid4())
        body = json.dumps({"type": "https://anvil.dev/problems/payload-too-large",
                           "title": "Payload too large", "status": 413,
                           "detail": "Request body exceeds configured limit",
                           "code": "payload_too_large", "request_id": request_id}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/problem+json"),
                                (b"x-request-id", request_id.encode())]})
        await send({"type": "http.response.body", "body": body})


logger = logging.getLogger("anvil_server")

#: OS errors that say where a file is, not whether the database answers.
_FILE_ERRORS = (FileNotFoundError, FileExistsError, PermissionError,
                IsADirectoryError, NotADirectoryError)


#: SQLSTATE query_canceled: PostgreSQL ended a statement at its
#: ``statement_timeout`` (see database.DatabaseLimits).
_QUERY_CANCELED = "57014"


def _causes(error: BaseException):
    """The error, SQLAlchemy's wrapped driver error and explicit ``raise ... from`` causes.

    Implicit context is not followed: it may be an unrelated earlier error.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        orig = getattr(current, "orig", None)
        current = orig if isinstance(orig, BaseException) else current.__cause__


def database_timed_out(error: BaseException) -> bool:
    """Whether PostgreSQL cancelled a statement that ran past its time limit."""
    return any(getattr(cause, "sqlstate", None) == _QUERY_CANCELED for cause in _causes(error))


def database_unreachable(error: BaseException) -> bool:
    """Whether a fault means the database could not be reached at all.

    Follows SQLAlchemy's wrapped driver error and explicit ``raise ... from``
    causes, but not implicit context, which may be an unrelated earlier error.
    """
    for current in _causes(error):
        if isinstance(current, OSError) and not isinstance(current, _FILE_ERRORS):
            return True
        if isinstance(current, DBAPIError) and current.connection_invalidated:
            return True
        if isinstance(current, SQLAlchemyTimeoutError):
            return True
    return False


app.add_middleware(BodyLimitMiddleware)


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    try:
        response = await call_next(request)
    except Exception as error:
        # The detail never names the exception, its SQL or a table: the
        # request id is the client's handle on the logged traceback.
        if database_timed_out(error):
            logger.error("Database statement timed out request_id=%s", request_id, exc_info=error)
            response = problem(request, 503, "not_ready", "Database did not answer in time")
        elif database_unreachable(error):
            logger.error("Database unreachable request_id=%s", request_id, exc_info=error)
            response = problem(request, 503, "not_ready", "Database unavailable")
        else:
            logger.error("Unhandled error request_id=%s", request_id, exc_info=error)
            response = problem(request, 500, "internal", "An internal error occurred")
    response.headers["X-Request-ID"] = request_id
    return response


# Outermost, so every response -- including a rejected oversized body and an
# unhandled error turned into a problem by request_context -- carries the
# security headers.
app.add_middleware(SecurityMiddleware)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    return problem(request, 400, "invalid_request", "Request failed schema validation")


@app.exception_handler(StarletteHTTPException)
async def unrouted(request: Request, exc: StarletteHTTPException):
    """Render routing failures as problems; routes return their own problems directly."""
    if exc.status_code == 405:
        response = problem(request, 405, "method_not_allowed",
                           f"This path does not accept {request.method}")
    elif exc.status_code == 404:
        response = problem(request, 404, "not_found", "No route matches this path")
    else:
        response = problem(request, exc.status_code,
                           "internal" if exc.status_code >= 500 else "invalid_request", str(exc.detail))
    response.headers.update(exc.headers or {})
    return response


def problem(request: Request, status: int, code: str, detail: str) -> JSONResponse:
    content = Problem(type=f"https://anvil.dev/problems/{code.replace('_', '-')}",
                      title=code.replace("_", " ").capitalize(), status=status,
                      detail=detail, code=code, request_id=request.state.request_id)
    return JSONResponse(content=content.model_dump(), status_code=status,
                        media_type="application/problem+json")


@app.get("/health/live")
@app.get("/v1/health/live")
async def live():
    return {"status": "ok"}


# Probes answer within 5 seconds even when an open connection stops
# answering; new connections are bounded separately by engine_for.
READY_TIMEOUT_SECONDS = 4.0

#: Probes past their budget, still releasing their connection. SQLAlchemy gives
#: a cancelled asyncpg connection up to two seconds to close gracefully, which
#: the probe's answer must not wait for. Held here so the task is not collected.
_abandoned_probes: set[asyncio.Task] = set()


async def _applied_migrations(engine) -> set[str]:
    async with engine.connect() as connection:
        return set((await connection.execute(text("SELECT version FROM schema_migrations"))).scalars())


async def _probe(engine) -> set[str]:
    """Read schema_migrations, answering within READY_TIMEOUT_SECONDS."""
    probe = asyncio.ensure_future(_applied_migrations(engine))
    try:
        done, _ = await asyncio.wait({probe}, timeout=READY_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        probe.cancel()
        raise
    if not done:
        probe.cancel()
        _abandoned_probes.add(probe)
        probe.add_done_callback(_abandoned_probes.discard)
        probe.add_done_callback(lambda task: task.cancelled() or task.exception())
        raise TimeoutError(f"schema_migrations not read within {READY_TIMEOUT_SECONDS}s")
    return probe.result()


@app.get("/health/ready")
@app.get("/v1/health/ready")
async def ready(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return problem(request, 503, "not_ready", "Persistence and authorization are not configured")
    if getattr(request.app.state, "cursor_secret", None) is None:
        logger.error("Readiness: ANVIL_CURSOR_SECRET is unset or shorter than 16 characters")
        return problem(request, 503, "not_ready", "Cursor secret is not configured")
    try:
        applied = await _probe(engine)
    except Exception as error:
        logger.error("Readiness: cannot read schema_migrations", exc_info=error)
        return problem(request, 503, "not_ready", "Database unavailable")
    missing = [migration for migration in REQUIRED_MIGRATIONS if migration not in applied]
    if missing:
        logger.error("Readiness: migrations not applied: %s", ", ".join(missing))
        return problem(request, 503, "not_ready", "Database schema is not fully migrated")
    return {"status": "ok"}


@app.post("/v1/projects")
async def create_project(request: Request, payload: ProjectCreate):
    # Credentials are bound to a project, so none can be checked for a project
    # that does not exist yet; the route still refuses anonymous callers first.
    try:
        bearer_token(request)
    except Unauthenticated:
        response = problem(request, 401, "unauthenticated", "Invalid credentials")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    return problem(request, 501, "not_implemented",
                   "Project creation is not available over HTTP; projects are provisioned by an operator")


@app.get("/v1/projects/{project_id}/runs/{run_id}")
async def get_project_run(request: Request, project_id: uuid.UUID, run_id: uuid.UUID):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return problem(request, 503, "not_ready", "Database unavailable")
    try:
        await authorize(engine, request, project_id, "runs:read")
    except Unauthenticated:
        response = problem(request, 401, "unauthenticated", "Invalid credentials")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    except AccessDenied:
        return problem(request, 403, "forbidden", "Access denied")
    run = await RunRepository(engine).get(project_id, run_id)
    if run is None:
        return problem(request, 404, "not_found", "Run not found")
    return run_resource(run)


@app.get("/v1/runs/{run_id}")
async def get_run(request: Request, run_id: uuid.UUID, project_id: uuid.UUID | None = None):
    if project_id is None:
        return problem(request, 400, "invalid_request", "Project scope is required")
    return await get_project_run(request, project_id, run_id)


class SealedIndexCache:
    """Least recently used projection indexes of sealed runs.

    A sealed run accepts no more events and stored events are immutable, so its
    index never goes stale. Callers still authorize and look the run up first,
    so a cached index is never served for a run that was deleted or denied.
    """

    def __init__(self, max_events: int):
        self.max_events = max_events
        self._indexes: OrderedDict[tuple, ProjectionIndex] = OrderedDict()

    def get(self, key: tuple) -> ProjectionIndex | None:
        index = self._indexes.get(key)
        if index is not None:
            self._indexes.move_to_end(key)
        return index

    def put(self, key: tuple, index: ProjectionIndex) -> None:
        if len(index) > self.max_events:
            return
        self._indexes[key] = index
        self._indexes.move_to_end(key)
        while sum(len(cached) for cached in self._indexes.values()) > self.max_events:
            self._indexes.popitem(last=False)


SEALED_CAPTURE_STATES = frozenset({"sealed_complete", "sealed_incomplete"})
sealed_indexes = SealedIndexCache(max_events=200_000)


async def _playback_index(request: Request, project_id: uuid.UUID, run_id: uuid.UUID,
                          version: str) -> ProjectionIndex | JSONResponse:
    """Authorize, load and order a recording, or return a problem response.

    Read-only throughout: no job is created and no broker is contacted.
    """
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return problem(request, 503, "not_ready", "Database unavailable")
    if version not in SUPPORTED_PROJECTION_VERSIONS:
        return problem(request, 400, "unsupported_projection_version",
                       f"Projection version {version!r} is not supported")
    try:
        await authorize(engine, request, project_id, "runs:read")
    except Unauthenticated:
        response = problem(request, 401, "unauthenticated", "Invalid credentials")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    except AccessDenied:
        return problem(request, 403, "forbidden", "Access denied")
    run = await RunRepository(engine).get(project_id, run_id)
    if run is None:
        return problem(request, 404, "not_found", "Run not found")
    key = (project_id, run_id, version)
    sealed = run.get("capture_status") in SEALED_CAPTURE_STATES
    if sealed and (index := sealed_indexes.get(key)) is not None:
        return index
    events = await EventRepository(engine).list_for_run(project_id, run_id)
    try:
        # Ordering a long recording is CPU-bound; a worker thread keeps the event loop serving.
        index = await asyncio.to_thread(ProjectionIndex, events, version=version, run_id=str(run_id))
    except PlaybackError as error:
        return problem(request, 422, "unprojectable_recording", str(error))
    if sealed:
        sealed_indexes.put(key, index)
    return index


def _fold(index: ProjectionIndex, position: int) -> tuple[dict, str]:
    projection = index.at(position)
    return projection, projection_hash(projection)


@app.get("/v1/projects/{project_id}/runs/{run_id}/projection")
async def get_projection(request: Request, project_id: uuid.UUID, run_id: uuid.UUID,
                         cursor: str | None = None,
                         projection_version: str = PROJECTION_VERSION):
    """Return the read-only projection of a recording, optionally seeking.

    Playback never schedules a job and never reaches the model broker; the
    response carries explicit mode labels asserting that.
    """
    index = await _playback_index(request, project_id, run_id, projection_version)
    if isinstance(index, JSONResponse):
        return index
    try:
        position = len(index) if cursor is None else index.position_of(cursor)
    except PlaybackError:
        return problem(request, 400, "invalid_cursor",
                       "Cursor does not identify an event in this recording")
    try:
        projection, digest = await asyncio.to_thread(_fold, index, position)
    except CanonicalizationError:
        return problem(request, 422, "unprojectable_recording",
                       "Recording cannot be projected: " + NO_CANONICAL_FORM)
    # The projection holds JSON values only, so it skips FastAPI's per-value
    # encoder walk, which costs more than the serialization itself.
    return JSONResponse({
        **PLAYBACK_MODE,
        "run_id": str(run_id),
        "projection_version": projection_version,
        "position": position,
        "event_count": len(index),
        "cursor": index.cursor(position),
        "next_cursor": index.cursor(position + 1) if position < len(index) else None,
        "projection_hash": digest,
        "projection": projection,
    })


@app.get("/v1/projects/{project_id}/runs/{run_id}/streams")
async def get_streams(request: Request, project_id: uuid.UUID, run_id: uuid.UUID,
                      projection_version: str = PROJECTION_VERSION):
    """Return reconstructed streaming presentations for a recording."""
    index = await _playback_index(request, project_id, run_id, projection_version)
    if isinstance(index, JSONResponse):
        return index
    try:
        records = reconstruct_streams(index.events)
    except StreamingError as error:
        return problem(request, 422, "unreconstructable_stream", str(error))
    return {
        **PLAYBACK_MODE,
        "run_id": str(run_id),
        "projection_version": projection_version,
        "streams": [
            {**record, "frames": [frame.as_dict() for frame in record["frames"]]}
            for record in records
        ],
    }
