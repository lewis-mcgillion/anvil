"""A created API key secret is shown once and never persisted in plaintext."""

import pytest
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.database import project_connection

from test_postgres_admin_contract import client, project_key
from test_postgres_integration import PROJECT, engine, new_uuid7  # noqa: F401


async def tables_containing(engine, project_id, needle):
    async with project_connection(engine, project_id) as connection:
        columns = (await connection.execute(text("""
            SELECT table_schema, table_name, column_name FROM information_schema.columns
            WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
              AND data_type IN ('text', 'character varying', 'character', 'json', 'jsonb', 'ARRAY')
        """))).all()
        found = []
        for schema, table, column in columns:
            hit = (await connection.execute(text(
                f'SELECT 1 FROM "{schema}"."{table}" WHERE "{column}"::text LIKE :pattern LIMIT 1'
            ), {"pattern": "%" + needle + "%"})).first()
            if hit:
                found.append(f"{table}.{column}")
        return found


@pytest.mark.asyncio
async def test_keyed_key_creation_stores_no_secret_and_replays_without_it(engine):
    app.state.engine = engine
    admin = await project_key(engine, PROJECT, ["admin"])
    headers = {**admin, "Idempotency-Key": str(new_uuid7())}
    url = f"/v1/projects/{PROJECT}/keys"
    body = {"name": str(new_uuid7()), "scopes": ["runs:read"]}
    async with client() as http:
        created = await http.post(url, json=body, headers=headers)
        assert created.status_code == 201, created.text
        secret = created.json()["secret"]
        listed = await http.get("/v1/projects", params={"project_id": str(PROJECT)},
                                headers={"Authorization": f"Bearer {secret}"})
        assert listed.status_code == 200, listed.text

        assert await tables_containing(engine, PROJECT, secret) == []

        replayed = await http.post(url, json=body, headers=headers)
        assert replayed.status_code == 201, replayed.text
        expected = {field: created.json()[field] for field in ("id", "name", "scopes", "created_at")}
        assert replayed.json() == expected

        conflict = await http.post(url, json={**body, "scopes": ["metrics:read"]}, headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
