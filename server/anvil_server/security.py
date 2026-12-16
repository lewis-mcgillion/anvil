"""Database-backed project authorization using one-way API key hashes or trusted OIDC grants."""

from uuid import UUID

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .auth import key_hash, validate_scopes
from .database import project_connection
from .oidc_claims import IdentityDenied
from .oidc_config import read_jwks
from .oidc_jwks import verify_project_token

OIDC_ROLE_SCOPES = {
    "viewer": frozenset({"runs:read", "suites:read"}),
    "editor": frozenset({"runs:read", "suites:read", "replay:write", "suites:write"}),
    "owner": frozenset({"runs:read", "suites:read", "replay:write", "suites:write"}),
}

JOB_SCOPES = {
    "seal": "capture:write",
    "export": "runs:read",
    "import": "replay:write",
    "reexecution": "replay:write",
    "comparison": "replay:write",
    "suite_run": "suites:write",
}


class AccessDenied(ValueError):
    pass


class Unauthenticated(AccessDenied):
    pass


async def authorize(engine: AsyncEngine, request: Request, project_id: UUID, required: str) -> None:
    if required not in await _scopes(engine, request, project_id):
        raise AccessDenied("Permission denied")


async def authorize_job(engine: AsyncEngine, request: Request, project_id: UUID,
                        job_kind: str | None) -> None:
    scopes = await _scopes(engine, request, project_id)
    if job_kind is None:
        return  # no such job in this project; the caller reports 404
    if "admin" not in scopes and JOB_SCOPES.get(job_kind) not in scopes:
        raise AccessDenied("Permission denied")


def bearer_token(request: Request) -> str:
    """Return the request's bearer credential, unverified, or raise Unauthenticated."""
    parts = request.headers.get("authorization", "").split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise Unauthenticated("Missing or invalid credentials")
    return parts[1]


async def _scopes(engine: AsyncEngine, request: Request, project_id: UUID) -> frozenset[str]:
    header = request.headers.get("authorization")
    parts = header.split() if header else []
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise Unauthenticated("Missing or invalid credentials")
    if parts[1].startswith("anv_"):
        return await _api_key_scopes(engine, project_id, parts[1])
    return await _oidc_scopes(engine, request, project_id, parts[1])


async def _api_key_scopes(engine: AsyncEngine, project_id: UUID, token: str) -> frozenset[str]:
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT scopes FROM api_keys WHERE project_id = :project
              AND key_hash = :hash AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > clock_timestamp())
        """), {"project": project_id, "hash": key_hash(token)})).first()
    if row is None:
        raise Unauthenticated("Missing or invalid credentials")
    try:
        return validate_scopes(row.scopes)
    except ValueError:
        return frozenset()


async def _oidc_scopes(engine: AsyncEngine, request: Request, project_id: UUID,
                       token: str) -> frozenset[str]:
    settings = getattr(request.app.state, "oidc", None)
    if settings is None:
        raise Unauthenticated("Missing or invalid credentials")
    issuer, audience, jwks_path = settings
    try:
        subject = verify_project_token(token, read_jwks(jwks_path), issuer=issuer,
                                       audience=audience, project_id=str(project_id))
    except IdentityDenied as error:
        raise Unauthenticated("Missing or invalid credentials") from error
    async with project_connection(engine, project_id) as connection:
        role = (await connection.execute(text("""
            SELECT g.role FROM project_grants g
              JOIN principals p ON p.id = g.principal_id AND p.organization_id = g.organization_id
            WHERE g.project_id = :project AND p.kind = 'user' AND p.subject = :subject
        """), {"project": project_id, "subject": subject})).scalar_one_or_none()
    if role is None:
        raise Unauthenticated("Missing or invalid credentials")
    return OIDC_ROLE_SCOPES[role]
