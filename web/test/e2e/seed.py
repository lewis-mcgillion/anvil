"""Seed the real-server dashboard test database."""

import asyncio
import json
import os
from uuid import UUID

from sqlalchemy import text

from anvil_server.auth import issue_key, key_hash
from anvil_server.database import engine_for, project_connection

ORGANIZATION = UUID("0199b167-0000-7000-8000-000000000001")
PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
PRINCIPAL = UUID("0199b167-0000-7000-8000-000000000041")


async def main():
    read_key, capture_key = issue_key(), issue_key()
    engine = engine_for(os.environ["ANVIL_DATABASE_URL"])
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                INSERT INTO organizations(id, slug, name)
                VALUES (:id, 'dashboard-e2e', 'Dashboard E2E')
                ON CONFLICT (id) DO NOTHING
            """), {"id": ORGANIZATION})
            await connection.execute(text("""
                INSERT INTO projects(id, organization_id, slug, name, retention_days)
                VALUES (:id, :organization, 'dashboard-e2e', 'Dashboard E2E', 30)
                ON CONFLICT (id) DO NOTHING
            """), {"id": PROJECT, "organization": ORGANIZATION})
            await connection.execute(text("""
                INSERT INTO principals(id, organization_id, subject, kind)
                VALUES (:id, :organization, 'dashboard-e2e', 'service')
                ON CONFLICT (id) DO NOTHING
            """), {"id": PRINCIPAL, "organization": ORGANIZATION})
            await connection.execute(text("""
                INSERT INTO project_grants(project_id, organization_id, principal_id, role)
                VALUES (:project, :organization, :principal, 'owner')
                ON CONFLICT (project_id, principal_id) DO NOTHING
            """), {"project": PROJECT, "organization": ORGANIZATION, "principal": PRINCIPAL})
        async with project_connection(engine, PROJECT) as connection:
            for name, secret, scopes in (
                ("dashboard-read", read_key, ["runs:read"]),
                ("dashboard-capture", capture_key, ["capture:write"]),
            ):
                await connection.execute(text("""
                    INSERT INTO api_keys(id, organization_id, project_id, principal_id,
                      name, key_prefix, key_hash, scopes)
                    VALUES (:id, :organization, :project, :principal,
                      :name, :prefix, :hash, :scopes)
                    ON CONFLICT (project_id, name) DO NOTHING
                """), {
                    "id": UUID("0199b167-0000-7000-8000-000000000051")
                    if name.endswith("read") else UUID("0199b167-0000-7000-8000-000000000061"),
                    "organization": ORGANIZATION, "project": PROJECT, "principal": PRINCIPAL,
                    "name": name, "prefix": secret[:16], "hash": key_hash(secret), "scopes": scopes,
                })
        print(json.dumps({"organization_id": str(ORGANIZATION), "project_id": str(PROJECT),
                          "principal_id": str(PRINCIPAL), "read_key": read_key,
                          "capture_key": capture_key}))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
