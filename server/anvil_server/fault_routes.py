"""Read-only fault report endpoints."""

from uuid import UUID

from fastapi import APIRouter, Request

from .faults.evidence import load_fault_report
from .routes import failure, scoped

router = APIRouter(prefix="/v1")


async def _get_report(request: Request, project_id: UUID, run_id: UUID, report_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    if run_id.version != 7 or report_id.version != 7:
        return failure(request, 404, "not_found")
    report = await load_fault_report(engine, project_id, run_id, report_id)
    if report is None:
        return failure(request, 404, "not_found")
    return report


@router.get("/projects/{project_id}/runs/{run_id}/fault-reports/{report_id}")
async def project_fault_report(request: Request, project_id: UUID, run_id: UUID, report_id: UUID):
    return await _get_report(request, project_id, run_id, report_id)


@router.get("/runs/{run_id}/fault-reports/{report_id}")
async def fault_report(request: Request, run_id: UUID, report_id: UUID,
                       project_id: UUID | None = None):
    if project_id is None:
        return failure(request, 400, "invalid_request")
    return await _get_report(request, project_id, run_id, report_id)
