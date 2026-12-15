"""Regression suite routes: suites, versions, runs and reports."""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .routes import failure, require_idempotency_key, scoped
from .suite_runs import (IdempotencyConflict, SuiteConflict, SuiteRejected, create_suite,
                         create_suite_run, create_suite_version, get_suite_run)
from .suites import SuiteError
from .suites.exporters import export_json, export_junit, export_markdown
from .suites.parser import MAX_SUITE_BYTES

router = APIRouter(prefix="/v1")


class SuiteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)


class SuiteVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yaml: str = Field(min_length=1, max_length=MAX_SUITE_BYTES)


class SuiteRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite_version_id: UUID


def explained(request: Request, status: int, code: str, error: Exception):
    from .app import problem
    return problem(request, status, code, str(error)[:1000])


@router.post("/projects/{project_id}/suites", status_code=201)
async def create_project_suite(request: Request, project_id: UUID, payload: SuiteCreate):
    engine, error = await scoped(request, project_id, "suites:write")
    if error is not None:
        return error
    key = require_idempotency_key(request)
    if key is None:
        return failure(request, 400, "invalid_request")
    try:
        return await create_suite(engine, project_id, payload.name, key)
    except IdempotencyConflict:
        return failure(request, 409, "conflict")


@router.post("/projects/{project_id}/suites/{suite_id}/versions", status_code=201)
async def create_project_suite_version(request: Request, project_id: UUID, suite_id: UUID,
                                       payload: SuiteVersionCreate):
    """Store a strictly parsed suite version. Identical content returns the existing version."""
    engine, error = await scoped(request, project_id, "suites:write")
    if error is not None:
        return error
    key = require_idempotency_key(request)
    if key is None:
        return failure(request, 400, "invalid_request")
    try:
        version = await create_suite_version(engine, project_id, suite_id, payload.yaml, key)
    except (SuiteError, SuiteRejected) as invalid:
        return explained(request, 400, "invalid_request", invalid)
    except SuiteConflict as conflict:
        return explained(request, 409, "conflict", conflict)
    except IdempotencyConflict:
        return failure(request, 409, "conflict")
    return version if version is not None else failure(request, 404, "not_found")


@router.post("/suites/{suite_id}/versions", status_code=201)
async def create_suite_version_by_project(request: Request, suite_id: UUID,
                                          payload: SuiteVersionCreate,
                                          project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await create_project_suite_version(request, project_id, suite_id, payload)


@router.post("/projects/{project_id}/suite-runs", status_code=202)
async def create_project_suite_run(request: Request, project_id: UUID, payload: SuiteRunCreate):
    """Queue a suite run. Poll the run in `Location` until its status is terminal."""
    engine, error = await scoped(request, project_id, "suites:write")
    if error is not None:
        return error
    key = require_idempotency_key(request)
    if key is None:
        return failure(request, 400, "invalid_request")
    try:
        accepted = await create_suite_run(engine, project_id, payload.suite_version_id, key)
    except SuiteConflict as conflict:
        return explained(request, 409, "conflict", conflict)
    except IdempotencyConflict:
        return failure(request, 409, "conflict")
    if accepted is None:
        return failure(request, 404, "not_found")
    return JSONResponse(
        status_code=202, content={field: accepted[field] for field in ("job_id", "job_url", "status")},
        headers={"Location": f"/v1/projects/{project_id}/suite-runs/{accepted['suite_run_id']}"})


@router.post("/suite-runs", status_code=202)
async def create_suite_run_by_project(request: Request, payload: SuiteRunCreate,
                                      project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await create_project_suite_run(request, project_id, payload)


@router.get("/projects/{project_id}/suite-runs/{suite_run_id}")
async def read_project_suite_run(request: Request, project_id: UUID, suite_run_id: UUID):
    engine, error = await scoped(request, project_id, "suites:read")
    if error is not None:
        return error
    run = await get_suite_run(engine, project_id, suite_run_id)
    return run if run is not None else failure(request, 404, "not_found")


@router.get("/suite-runs/{suite_run_id}")
async def read_suite_run(request: Request, suite_run_id: UUID, project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await read_project_suite_run(request, project_id, suite_run_id)


@router.get("/projects/{project_id}/suite-runs/{suite_run_id}/report")
async def read_project_suite_run_report(request: Request, project_id: UUID, suite_run_id: UUID,
                                        format: str = "json"):
    """Render a finished run. A run that has not finished has no report yet: `409`."""
    engine, error = await scoped(request, project_id, "suites:read")
    if error is not None:
        return error
    if format not in {"json", "junit", "markdown"}:
        return failure(request, 400, "invalid_request")
    run = await get_suite_run(engine, project_id, suite_run_id)
    if run is None:
        return failure(request, 404, "not_found")
    if run["status"] != "succeeded":
        return failure(request, 409, "conflict")
    cases = run["cases"]
    if format == "junit":
        return Response(export_junit(cases), media_type="application/xml")
    if format == "markdown":
        return Response(export_markdown(cases), media_type="text/markdown")
    return {"suite_run_id": run["id"], "format": "json", "content": export_json(cases),
            "artifact_refs": [case["reexecution_id"] for case in cases]}


@router.get("/suite-runs/{suite_run_id}/report")
async def read_suite_run_report(request: Request, suite_run_id: UUID,
                                project_id: UUID | None = None, format: str = "json"):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await read_project_suite_run_report(request, project_id, suite_run_id, format)
