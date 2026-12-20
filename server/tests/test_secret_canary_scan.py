"""After the PostgreSQL suite, no table may hold a secret the suite planted.

Run with ANVIL_CANARY_FILE (written by conftest.py during the suite) and
ANVIL_CANARY_SCAN_DATABASE_URL, a role that bypasses row-level security so the
scan sees every project's rows.
"""

import json
import os

import pytest
import pytest_asyncio
from sqlalchemy import text

from anvil_server.database import DatabaseLimits, engine_for

from test_postgres_integration import new_uuid7

#: An offline audit after the whole suite: it reads every row of every table, so
#: neither the API's 10-second statement limit nor any idle limit applies. Zero
#: sends no setting, leaving the scan role's own (unbounded by default) in force.
SCAN_DATABASE_LIMITS = DatabaseLimits(statement_timeout_seconds=0, idle_in_transaction_timeout_seconds=0)

SCANNED_TYPES = ("text", "character varying", "character", "json", "jsonb", "ARRAY", "bytea")


async def leaks(connection, canaries):
    columns = (await connection.execute(text("""
        SELECT c.table_schema, c.table_name, c.column_name, c.data_type
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE t.table_type = 'BASE TABLE'
          AND c.table_schema NOT IN ('pg_catalog', 'information_schema')
          AND c.data_type::text = ANY(CAST(:types AS text[]))
        ORDER BY 1, 2, 3
    """), {"types": list(SCANNED_TYPES)})).all()
    found = []
    for schema, table, column, data_type in columns:
        # Replay looks a request up by its Idempotency-Key, so that one column stores it by design.
        values = [value for kind, value in canaries
                  if not (kind == "idempotency_key" and (table, column) == ("idempotency_keys", "key"))]
        contains = (f'position(convert_to(v, \'UTF8\') in t."{column}") > 0' if data_type == "bytea"
                    else f'strpos(t."{column}"::text, v) > 0')
        hits = (await connection.execute(text(f"""
            SELECT v FROM unnest(CAST(:values AS text[])) AS v
            WHERE EXISTS (SELECT 1 FROM "{schema}"."{table}" t WHERE {contains})
        """), {"values": values})).scalars().all()
        found += [f"{table}.{column}" for _ in hits]
    return found


def scan_engine_for(url):
    return engine_for(url, SCAN_DATABASE_LIMITS)


def test_the_scan_is_not_cut_off_by_the_api_statement_limit(monkeypatch):
    # The scan reads every row of every table after the whole suite, far longer than one request.
    monkeypatch.setenv("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", "1")
    engine = scan_engine_for("postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil")
    captured = {}
    engine.sync_engine.dialect.connect = lambda *args, **kwargs: captured.update(kwargs)
    engine.sync_engine.pool._creator()
    assert captured["server_settings"] == {}
    assert captured["command_timeout"] is None


@pytest_asyncio.fixture
async def scan_engine():
    url = os.environ.get("ANVIL_CANARY_SCAN_DATABASE_URL")
    if not url:
        pytest.skip("ANVIL_CANARY_SCAN_DATABASE_URL not configured")
    engine = scan_engine_for(url)
    async with engine.connect() as connection:
        sees_all = (await connection.execute(text("""
            SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user
        """))).scalar_one()
    assert sees_all, "the scan role must bypass row-level security to see every row"
    yield engine
    await engine.dispose()


@pytest.mark.asyncio
async def test_no_table_stores_a_planted_canary(scan_engine):
    path = os.environ.get("ANVIL_CANARY_FILE")
    assert path, "set ANVIL_CANARY_FILE to the file the PostgreSQL suite planted into"
    with open(path, encoding="utf-8") as lines:
        canaries = {(entry["kind"], entry["value"]) for entry in map(json.loads, lines)}
    assert {kind for kind, _ in canaries} >= {"secret", "idempotency_key"}, "nothing was planted"
    async with scan_engine.connect() as connection:
        assert await leaks(connection, sorted(canaries)) == []


@pytest.mark.asyncio
async def test_the_scan_reports_a_canary_left_in_a_table(scan_engine):
    canary, key = f"canary-{new_uuid7()}", f"key-{new_uuid7()}"
    async with scan_engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text("""
                INSERT INTO organizations(id, slug, name) VALUES (:id, :slug, :name)
            """), {"id": new_uuid7(), "slug": f"canary-{new_uuid7().hex[:12]}", "name": canary})
            assert await leaks(connection, [("secret", canary)]) == ["organizations.name"]
            await connection.execute(text("""
                INSERT INTO idempotency_keys(project_id, key, request_hash, status_code, response)
                VALUES ('0199b167-0000-7000-8000-000000000011', :key, repeat('0', 64), 200, '{}')
            """), {"key": key})
            assert await leaks(connection, [("idempotency_key", key)]) == []
            assert await leaks(connection, [("secret", key)]) == ["idempotency_keys.key"]
        finally:
            await transaction.rollback()
