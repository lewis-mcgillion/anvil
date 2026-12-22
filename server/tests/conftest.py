"""Shared setup for the server tests.

Record every secret the tests send so test_secret_canary_scan.py can prove none was stored.
Set ANVIL_CANARY_FILE to collect them. Each line is a JSON object with the canary's kind
and value. Without the variable nothing is recorded.

With ANVIL_TEST_DATABASE_URL set, seed the tenants the Postgres tests share before any test
runs. The seed is idempotent, so a migrated database is enough, and it matches the rows
tests/tenant-isolation.sql and CI insert.

Put the SDK's test directory on the path, so tests here import the linear-time
guard from sdk/python/tests/linear_time.py.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

import anvil_server.auth

CANARY_FILE = os.environ.get("ANVIL_CANARY_FILE")

sys.path.append(str(Path(__file__).resolve().parents[2] / "sdk" / "python" / "tests"))
# The repository root, for tests that import the `scripts` helpers. Mutation
# testing runs from a copy of server/, where the root is not on the path.
sys.path.append(str(Path(__file__).resolve().parents[2]))


def plant(value: str, kind: str = "secret") -> str:
    if CANARY_FILE:
        with open(CANARY_FILE, "a", encoding="utf-8") as canaries:
            canaries.write(json.dumps({"kind": kind, "value": value}) + "\n")
    return value


# Patched at import, before any test module or anvil_server.routes binds these names.
_issue_key = anvil_server.auth.issue_key
_send = httpx.AsyncClient.send


def _issue_planted_key() -> str:
    return plant(_issue_key())


async def _send_planting_idempotency_key(self, request, **kwargs):
    key = request.headers.get("idempotency-key")
    if key:
        plant(key, "idempotency_key")
    return await _send(self, request, **kwargs)


if CANARY_FILE:
    anvil_server.auth.issue_key = _issue_planted_key
    httpx.AsyncClient.send = _send_planting_idempotency_key


@pytest.fixture(autouse=True)
def _restore_app_state():
    """Put app.state back after each test, so no test inherits another's engine or secrets.

    Tests set app.state.engine, cursor_secret and others directly, and a
    TestClient lifespan sets them too. Restored in place, so anything holding
    the state object sees the same values a test that ran alone would see.
    """
    from anvil_server.app import app

    saved = dict(app.state._state)
    yield
    app.state._state.clear()
    app.state._state.update(saved)


ORGANIZATION = "0199b167-0000-7000-8000-000000000001"
# (project, slug, run, stream or None)
SEED = (("0199b167-0000-7000-8000-000000000011", "one", "0199b167-0000-7000-8000-000000000021",
         "0199b167-0000-7000-8000-000000000031"),
        ("0199b167-0000-7000-8000-000000000012", "two", "0199b167-0000-7000-8000-000000000022", None))


async def seed(url: str) -> None:
    from uuid import UUID

    from sqlalchemy import text

    from anvil_server.database import engine_for, project_connection

    engine = engine_for(url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                INSERT INTO organizations (id, slug, name) VALUES (:id, 'tenant-test', 'Tenant test')
                ON CONFLICT DO NOTHING
            """), {"id": ORGANIZATION})
        for project, slug, run, stream in SEED:
            async with project_connection(engine, UUID(project)) as connection:
                await connection.execute(text("""
                    INSERT INTO projects (id, organization_id, slug, name)
                    VALUES (:project, :organization, :slug, :name) ON CONFLICT DO NOTHING
                """), {"project": project, "organization": ORGANIZATION, "slug": slug,
                       "name": slug.capitalize()})
                await connection.execute(text("""
                    INSERT INTO runs (id, project_id) VALUES (:run, :project) ON CONFLICT DO NOTHING
                """), {"run": run, "project": project})
                if stream:
                    await connection.execute(text("""
                        INSERT INTO run_streams (id, run_id, project_id, name)
                        VALUES (:stream, :run, :project, 'main') ON CONFLICT DO NOTHING
                    """), {"stream": stream, "run": run, "project": project})
    finally:
        await engine.dispose()


def pytest_sessionstart(session):
    url = os.environ.get("ANVIL_TEST_DATABASE_URL")
    if url:
        asyncio.run(seed(url))
