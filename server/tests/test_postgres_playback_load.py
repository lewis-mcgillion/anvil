"""A cold seek against real PostgreSQL (#477), activated by ANVIL_TEST_DATABASE_URL.

Loading a recording converts only the columns the driver returns as UUID and
datetime objects; the events it returns are what the per-value walk produced,
and a cold seek reads the events once, in one statement.
"""

import json
import os
import secrets
import time
from datetime import datetime, timezone
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import text

from anvil_server import app as app_module
from anvil_server import repositories
from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.capture import create_run, ingest, seal_run
from anvil_server.database import engine_for, project_connection
from anvil_server.events import Event
from anvil_server.playback import ProjectionIndex, projection_hash
from anvil_server.repositories import EventRepository, json_safe

PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
ORGANIZATION = "0199b167-0000-7000-8000-000000000001"


def new_uuid7():
    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
    return UUID(int=(timestamp << 80) | (7 << 76) | (secrets.randbits(12) << 64)
                | (2 << 62) | secrets.randbits(62))


@pytest_asyncio.fixture
async def engine():
    url = os.environ.get("ANVIL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ANVIL_TEST_DATABASE_URL not configured")
    engine = engine_for(url)
    yield engine
    await engine.dispose()


def _events(run_id, stream_id, calls):
    common = {"schema_version": "1", "run_id": run_id, "stream_id": stream_id,
              "occurred_at": datetime(2026, 12, 17, 20, 45, 3, 123456, tzinfo=timezone.utc),
              "replay_safe": True, "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"}
    events = [Event(**common, event_id=new_uuid7(), sequence=0, type="run.started",
                    payload={"agent": {"name": "demo"}})]
    for number in range(calls):
        invocation, request_id = new_uuid7(), new_uuid7()
        arguments = {"query": f"q{number}", "filters": [{"k": "v", "n": number, "x": 0.5}],
                     "flags": [True, False, None], "text": "caf\u00e9 \U0001f600 \"q\"\n"}
        events.append(Event(**common, event_id=request_id, sequence=len(events),
                            type="tool.requested", invocation_id=invocation,
                            parent_event_ids=[events[-1].event_id],
                            payload={"tool_name": "search", "arguments": arguments}))
        events.append(Event(**common, event_id=new_uuid7(), sequence=len(events),
                            type="tool.completed", invocation_id=invocation,
                            parent_event_ids=[request_id],
                            payload={"tool_name": "search", "arguments": arguments,
                                     "result": {"hits": [{"rank": rank, "score": rank / 3}
                                                         for rank in range(5)]}}))
    events.append(Event(**common, event_id=new_uuid7(), sequence=len(events),
                        type="run.completed", parent_event_ids=[events[-1].event_id],
                        payload={"outcome": "succeeded"}))
    return events


async def _sealed_run(engine, calls=50):
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, _events(run_id, stream_id, calls))
    await seal_run(engine, PROJECT, run_id)
    return run_id


async def _walked(engine, run_id):
    """The events as every value was converted before #477."""
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT event_id, run_id, stream_id, sequence, event_type AS type,
                   occurred_at, trace_id, span_id, parent_event_ids,
                   invocation_id, payload
            FROM events WHERE project_id = :project AND run_id = :run
            ORDER BY stream_id, sequence
        """), {"project": PROJECT, "run": run_id})).mappings().all()
    return [{key: json_safe(value) for key, value in row.items()} for row in rows]


@pytest.mark.asyncio
async def test_loaded_events_are_byte_identical_and_payloads_are_not_walked(engine, monkeypatch):
    run_id = await _sealed_run(engine)
    expected = await _walked(engine, run_id)
    calls = []

    def counting_json_safe(value):
        calls.append(value)
        return json_safe(value)

    monkeypatch.setattr(repositories, "json_safe", counting_json_safe)
    events = await EventRepository(engine).list_for_run(PROJECT, run_id)

    assert json.dumps(events) == json.dumps(expected)
    assert events[0]["occurred_at"] == "2026-12-17T20:45:03.123Z"
    # The uuid and timestamp columns only, never a payload value.
    assert len(calls) <= 5 * len(events)
    index = ProjectionIndex(events, run_id=str(run_id))
    reference = ProjectionIndex(expected, run_id=str(run_id))
    for position in range(len(events) + 1):
        assert projection_hash(index.at(position)) == projection_hash(reference.at(position))


async def _read_key(engine):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'service')
        """), {"id": principal, "organization": ORGANIZATION, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash,
              ARRAY['runs:read'])
        """), {"id": key_id, "organization": ORGANIZATION, "project": PROJECT,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token)})
    return token


@pytest.mark.asyncio
async def test_a_cold_seek_reads_the_events_once_and_matches_the_reference(engine, monkeypatch):
    run_id = await _sealed_run(engine)
    token = await _read_key(engine)
    expected_events = await _walked(engine, run_id)
    reference = ProjectionIndex(expected_events, run_id=str(run_id))
    monkeypatch.setattr(app_module, "sealed_indexes", app_module.SealedIndexCache(max_events=200_000))
    app.state.engine = engine
    app.state.cursor_secret = b"playback-load-cursor-secret"
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        url = f"/v1/projects/{PROJECT}/runs/{run_id}/projection"
        headers = {"Authorization": f"Bearer {token}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            cursor = reference.cursor(len(reference) - 3)
            cold = await client.get(url, params={"cursor": cursor}, headers=headers)
            cold_reads = [item for item in statements if "FROM events" in item]
            statements.clear()
            warm = await client.get(url, params={"cursor": cursor}, headers=headers)
            warm_reads = [item for item in statements if "FROM events" in item]
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert cold.status_code == 200, cold.text
    assert len(cold_reads) == 1
    assert warm_reads == []
    assert cold.content == warm.content
    position = len(reference) - 3
    projection = reference.at(position)
    assert cold.json()["position"] == position
    assert cold.json()["projection"] == projection
    assert cold.json()["projection_hash"] == projection_hash(projection)
