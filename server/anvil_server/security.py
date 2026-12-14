"""Database-backed project authorization using one-way API key hashes or trusted OIDC grants."""

from uuid import UUID

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .auth import key_hash, allows
from .database import project_connection
from .oidc_claims import IdentityDenied
from .oidc_config import read_jwks
from .oidc_jwks import verify_project_token

OIDC_ROLE_SCOPES = {
    "viewer": frozenset({"runs:read", "suites:read"}),
    "editor": frozenset({"runs:read", "suites:read", "replay:write", "suites:write"}),
    "owner": frozenset({"runs:read", "suites:read", "replay:write", "suites:write"}),
}


class AccessDenied(ValueError):
    pass


class Unauthenticated(AccessDenied):
    pass


def _credential(header: str | None) -> str:
    parts = header.split() if header else []
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise Unauthenticated("Missing or invalid credentials")
    return parts[1]


async def authorize(engine: AsyncEngine, request: Request, project_id: UUID, required: str) -> None:
    token = _credential(request.headers.get("authorization"))
    if token.startswith("anv_"):
        scopes = await _api_key_scopes(engine, project_id, token)
        if not allows(scopes, required):
            raise AccessDenied("Permission denied")
        return
    if required not in await _oidc_scopes(engine, request, project_id, token):
        raise AccessDenied("Permission denied")


async def _api_key_scopes(engine: AsyncEngine, project_id: UUID, token: str) -> list[str]:
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT scopes FROM api_keys WHERE project_id = :project
              AND key_hash = :hash AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > clock_timestamp())
        """), {"project": project_id, "hash": key_hash(token)})).first()
    if row is None:
        raise Unauthenticated("Missing or invalid credentials")
    return row.scopes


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
