"""A cold seek reads a whole recording in a process that may have just started (#477).

Profiling showed where its time went beyond a warm seek: walking every decoded
payload value again after the driver had already produced JSON values, and a
full garbage collection over everything the process built at import, which the
first large read after a start set off. These tests pin each fix without timing
anything, so they hold on any machine.
"""

from __future__ import annotations

import gc
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from anvil_server import repositories
from anvil_server.app import app
from anvil_server.repositories import EventRepository, json_safe

PROJECT = uuid.UUID("0199b167-0000-7000-8000-000000000011")
RUN = uuid.UUID("0199b167-0000-7000-8000-000000000021")
COLUMNS = ("event_id", "run_id", "stream_id", "sequence", "type", "occurred_at", "trace_id",
           "span_id", "parent_event_ids", "invocation_id", "payload")
# Every column but the two jsonb ones, which the driver already decodes to JSON values.
SCALAR_COLUMNS = len(COLUMNS) - 2


def driver_rows(count: int) -> list[tuple]:
    """Rows as asyncpg returns them: UUID and datetime objects, decoded jsonb."""
    stream = uuid.UUID("0199b167-0000-7000-8000-0000000000a1")
    rows = []
    for sequence in range(count):
        payload = {"tool_name": "search", "result": {"hits": [
            {"rank": rank, "title": f"source {sequence}-{rank}", "score": rank / 4,
             "tags": ["a", "b", {"nested": [True, None, 0]}]} for rank in range(40)]}}
        rows.append((uuid.UUID(int=sequence + 1), RUN, stream, sequence, "tool.completed",
                     datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc),
                     "4bf92f3577b34da6a3ce929d0e0e4736", None,
                     [str(uuid.UUID(int=sequence))] if sequence else [],
                     uuid.UUID(int=10_000 + sequence), payload))
    return rows


class DriverResult:
    def __init__(self, rows):
        self.rows = rows

    def keys(self):
        return list(COLUMNS)

    def all(self):
        return list(self.rows)

    def mappings(self):
        return DriverMappings(self.rows)


class DriverMappings:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return [dict(zip(COLUMNS, row)) for row in self.rows]


class DriverConnection:
    def __init__(self, rows):
        self.rows = rows
        self.queries = 0

    async def execute(self, statement, parameters=None):
        self.queries += 1
        return DriverResult(self.rows)


@pytest.fixture
def stored(monkeypatch):
    rows = driver_rows(25)
    connection = DriverConnection(rows)

    @asynccontextmanager
    async def project_connection(engine, project_id):
        assert project_id == PROJECT
        yield connection

    monkeypatch.setattr(repositories, "project_connection", project_connection)
    return rows, connection


@pytest.mark.asyncio
async def test_loading_a_recording_converts_only_the_columns_the_driver_types(stored, monkeypatch):
    rows, connection = stored
    expected = [{key: json_safe(value) for key, value in zip(COLUMNS, row)} for row in rows]
    calls = []

    def counting_json_safe(value):
        calls.append(value)
        return json_safe(value)

    monkeypatch.setattr(repositories, "json_safe", counting_json_safe)
    events = await EventRepository(object()).list_for_run(PROJECT, RUN)

    # Byte for byte what the per-value walk produced, key order included.
    assert json.dumps(events) == json.dumps(expected)
    assert connection.queries == 1
    # A payload holds hundreds of values; none of them is visited again.
    assert len(calls) <= SCALAR_COLUMNS * len(rows)


@pytest.mark.asyncio
async def test_loaded_events_hold_json_values_only(stored):
    events = await EventRepository(object()).list_for_run(PROJECT, RUN)
    first = events[0]
    assert first["event_id"] == str(uuid.UUID(int=1))
    assert first["run_id"] == str(RUN)
    assert first["occurred_at"] == "2026-01-02T03:04:05.678Z"
    assert first["invocation_id"] == str(uuid.UUID(int=10_000))
    assert first["span_id"] is None
    assert json.loads(json.dumps(events)) == events


def test_startup_freezes_the_heap_built_at_import():
    """Objects built at import live as long as the process; no collection walks them again."""
    with TestClient(app):
        assert gc.get_freeze_count() > 0
        walked = {id(item) for item in gc.get_objects()}
        assert id(app.router.routes) not in walked
