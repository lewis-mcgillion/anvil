"""Seed a project and two API keys for the real-server dashboard test.

Prints the project ID and keys as JSON. The schema forbids one key holding
both capture:write and runs:read, so the dashboard reads with one key and the
test captures with the other.
"""

import asyncio
import json
import os

from sqlalchemy import text

from anvil_server.auth import issue_key, key_hash
from anvil_server.database import engine_for, project_connection
from anvil_server.identifiers import new_uuid7


async def main() -> None:
    organization, project, principal = new_uuid7(), new_uuid7(), new_uuid7()
    keys = {"read_key": (issue_key(), "runs:read"), "capture_key": (issue_key(), "capture:write")}
    engine = engine_for(os.environ["ANVIL_DATABASE_URL"])
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                INSERT INTO organizations(id, slug, name)
                VALUES (:id, 'dashboard-e2e', 'Dashboard E2E')
            """), {"id": organization})
            await connection.execute(text("""
                INSERT INTO projects(id, organization_id, slug, name)
                VALUES (:id, :organization, 'dashboard-e2e', 'Dashboard E2E')
            """), {"id": project, "organization": organization})
            await connection.execute(text("""
                INSERT INTO principals(id, organization_id, subject, kind)
                VALUES (:id, :organization, 'dashboard-e2e', 'service')
            """), {"id": principal, "organization": organization})
        async with project_connection(engine, project) as connection:
            for name, (secret, scope) in keys.items():
                await connection.execute(text("""
                    INSERT INTO api_keys(id, organization_id, project_id, principal_id,
                      name, key_prefix, key_hash, scopes)
                    VALUES (:id, :organization, :project, :principal,
                      :name, :prefix, :hash, ARRAY[:scope])
                """), {"id": new_uuid7(), "organization": organization, "project": project,
                       "principal": principal, "name": name, "prefix": secret[:16],
                       "hash": key_hash(secret), "scope": scope})
    finally:
        await engine.dispose()
    print(json.dumps({"project_id": str(project),
                      **{name: secret for name, (secret, _) in keys.items()}}))


if __name__ == "__main__":
    asyncio.run(main())
