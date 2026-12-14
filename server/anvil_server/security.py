"""Database-backed project authorization using one-way API key hashes."""

from uuid import UUID

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .auth import bearer_token, key_hash, allows
from .database import project_connection


class AccessDenied(ValueError):
    pass


class Unauthenticated(AccessDenied):
    pass


JOB_SCOPES = {
    "seal": "capture:write",
    "export": "runs:read",
    "import": "replay:write",
    "reexecution": "replay:write",
    "comparison": "replay:write",
    "suite_run": "suites:write",
}


async def authorize(engine: AsyncEngine, request: Request, project_id: UUID, required: str) -> None:
    try:
        token = bearer_token(request.headers.get("authorization"))
    except ValueError as error:
        raise Unauthenticated("Missing or invalid credentials") from error
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT scopes FROM api_keys WHERE project_id = :project
              AND key_hash = :hash AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > clock_timestamp())
        """), {"project": project_id, "hash": key_hash(token)})).first()
    if row is None:
        raise Unauthenticated("Missing or invalid credentials")
    if not allows(row.scopes, required):
        raise AccessDenied("Permission denied")


async def authorize_job(engine: AsyncEngine, request: Request, project_id: UUID,
                        job_kind: str | None) -> None:
    try:
        token = bearer_token(request.headers.get("authorization"))
    except ValueError as error:
        raise Unauthenticated("Missing or invalid credentials") from error
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT scopes FROM api_keys WHERE project_id = :project
              AND key_hash = :hash AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > clock_timestamp())
        """), {"project": project_id, "hash": key_hash(token)})).first()
    if row is None:
        raise Unauthenticated("Missing or invalid credentials")
    if job_kind is None:
        return  # no such job in this project; the caller reports 404
    required = JOB_SCOPES.get(job_kind)
    if not allows(row.scopes, "admin") and (required is None or not allows(row.scopes, required)):
        raise AccessDenied("Permission denied")
