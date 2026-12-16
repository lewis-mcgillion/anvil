"""Queueing a comparison exactly once per Idempotency-Key, without PostgreSQL.

``queue_comparison`` writes the job and the comparison on the caller's
connection, so the route can check the key, queue the work and store the key in
one transaction under the key's advisory lock. These tests drive that code with
a fake connection that records every statement, so the exact writes (and the
fact that they all go through the one connection the caller passed) are checked
without a database. The PostgreSQL integration tests cover the real round trip,
including six concurrent requests.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from anvil_server import comparisons
from anvil_server import routes as routes_module
from anvil_server.app import app
from anvil_server.comparisons import ComparisonError, create_comparison, queue_comparison

PROJECT = uuid.UUID("0199b167-0000-7000-8000-0000000000a1")
RECORDING = uuid.UUID("0199b167-0000-7000-8000-0000000000a2")
RUN = uuid.UUID("0199b167-0000-7000-8000-0000000000a3")
BASELINE_RUN = uuid.UUID("0199b167-0000-7000-8000-0000000000a4")
COMPARISON_ID = uuid.UUID("0199b167-0000-7000-8000-0000000000b1")
JOB_ID = uuid.UUID("0199b167-0000-7000-8000-0000000000b2")

BASELINE_SQL = (
    "SELECT recordings.run_id, runs.capture_status FROM recordings "
    "JOIN runs ON runs.id = recordings.run_id "
    "WHERE recordings.project_id = :project AND recordings.id = :recording")
CANDIDATE_SQL = (
    "SELECT id, capture_status FROM runs "
    "WHERE project_id = :project AND id = :run")
JOB_SQL = (
    "INSERT INTO jobs (id, project_id, kind, max_attempts) "
    "VALUES (:id, :project, 'comparison', 3)")
COMPARISON_SQL = (
    "INSERT INTO comparisons (id, project_id, baseline_recording_id, "
    "candidate_run_id, job_id, judge_profile) "
    "VALUES (:id, :project, :baseline, :candidate, :job, :judge)")


class Result:
    def __init__(self, row=None):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row


class FakeConnection:
    """Records each statement and answers the two lookups from fixed rows."""

    def __init__(self, *, baseline=True, candidate=True):
        self.baseline = {"run_id": BASELINE_RUN, "capture_status": "sealed"} if baseline else None
        self.candidate = {"id": RUN, "capture_status": "sealed"} if candidate else None
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, parameters=None):
        sql = " ".join(str(statement).split())
        self.calls.append((sql, parameters))
        if sql == BASELINE_SQL:
            return Result(self.baseline)
        if sql == CANDIDATE_SQL:
            return Result(self.candidate)
        return Result(None)


@pytest.fixture
def ids(monkeypatch):
    """Make the two generated ids predictable, in the order they are drawn."""
    drawn = iter([COMPARISON_ID, JOB_ID])
    monkeypatch.setattr(comparisons, "new_uuid7", lambda: next(drawn))


@pytest.mark.asyncio
async def test_queue_comparison_writes_job_and_comparison_on_the_callers_connection(ids):
    connection = FakeConnection()

    queued = await queue_comparison(
        connection, PROJECT, baseline_recording_id=RECORDING,
        candidate_run_id=RUN, judge_profile="strict")

    assert queued == {"comparison_id": COMPARISON_ID, "job_id": JOB_ID, "status": "queued"}
    assert connection.calls == [
        (BASELINE_SQL, {"project": PROJECT, "recording": RECORDING}),
        (CANDIDATE_SQL, {"project": PROJECT, "run": RUN}),
        (JOB_SQL, {"id": JOB_ID, "project": PROJECT}),
        (COMPARISON_SQL, {"id": COMPARISON_ID, "project": PROJECT,
                          "baseline": RECORDING, "candidate": RUN,
                          "job": JOB_ID, "judge": "strict"}),
    ]


@pytest.mark.asyncio
async def test_queue_comparison_defaults_to_no_judge_profile(ids):
    connection = FakeConnection()

    await queue_comparison(connection, PROJECT, baseline_recording_id=RECORDING,
                           candidate_run_id=RUN)

    assert connection.calls[-1][1]["judge"] is None


@pytest.mark.asyncio
async def test_a_missing_baseline_queues_nothing(ids):
    connection = FakeConnection(baseline=False)

    with pytest.raises(ComparisonError, match="^baseline recording not found$"):
        await queue_comparison(connection, PROJECT, baseline_recording_id=RECORDING,
                               candidate_run_id=RUN)

    assert connection.calls == [(BASELINE_SQL, {"project": PROJECT, "recording": RECORDING})]


@pytest.mark.asyncio
async def test_a_missing_candidate_queues_nothing(ids):
    connection = FakeConnection(candidate=False)

    with pytest.raises(ComparisonError, match="^candidate run not found$"):
        await queue_comparison(connection, PROJECT, baseline_recording_id=RECORDING,
                               candidate_run_id=RUN)

    assert [sql for sql, _ in connection.calls] == [BASELINE_SQL, CANDIDATE_SQL]


@pytest.mark.asyncio
async def test_each_queued_comparison_gets_fresh_distinct_ids():
    first, second = FakeConnection(), FakeConnection()

    a = await queue_comparison(first, PROJECT, baseline_recording_id=RECORDING,
                               candidate_run_id=RUN)
    b = await queue_comparison(second, PROJECT, baseline_recording_id=RECORDING,
                               candidate_run_id=RUN)

    assert isinstance(a["comparison_id"], uuid.UUID) and isinstance(a["job_id"], uuid.UUID)
    assert len({a["comparison_id"], a["job_id"], b["comparison_id"], b["job_id"]}) == 4
    assert first.calls[-1][1]["job"] == a["job_id"]
    assert first.calls[-2][1]["id"] == a["job_id"]


@pytest.mark.asyncio
async def test_create_comparison_queues_in_its_own_project_transaction(ids, monkeypatch):
    connection = FakeConnection()
    engine = object()
    opened = []

    @asynccontextmanager
    async def scope(engine_, project_id):
        opened.append((engine_, project_id))
        yield connection

    monkeypatch.setattr(comparisons, "project_connection", scope)

    queued = await create_comparison(engine, PROJECT, baseline_recording_id=RECORDING,
                                     candidate_run_id=RUN, judge_profile="strict")

    assert opened == [(engine, PROJECT)]
    assert queued == {"comparison_id": COMPARISON_ID, "job_id": JOB_ID, "status": "queued"}
    assert connection.calls[0] == (BASELINE_SQL, {"project": PROJECT, "recording": RECORDING})
    assert connection.calls[1] == (CANDIDATE_SQL, {"project": PROJECT, "run": RUN})
    assert connection.calls[-1][1] == {"id": COMPARISON_ID, "project": PROJECT,
                                       "baseline": RECORDING, "candidate": RUN,
                                       "job": JOB_ID, "judge": "strict"}


@pytest.mark.asyncio
async def test_create_comparison_defaults_to_no_judge_profile(ids, monkeypatch):
    connection = FakeConnection()

    @asynccontextmanager
    async def scope(engine_, project_id):
        yield connection

    monkeypatch.setattr(comparisons, "project_connection", scope)

    await create_comparison(object(), PROJECT, baseline_recording_id=RECORDING,
                            candidate_run_id=RUN)

    assert connection.calls[-1][1]["judge"] is None


# The route: one comparison per key, against an in-memory idempotency table.

class KeyStore:
    """An in-memory stand-in for ``idempotency_keys`` and the queued rows."""

    def __init__(self):
        self.keys: dict[tuple, dict] = {}
        self.connections: list["RouteConnection"] = []


class RouteConnection(FakeConnection):
    def __init__(self, store: KeyStore):
        super().__init__()
        self.store = store
        store.connections.append(self)

    async def execute(self, statement, parameters=None):
        sql = " ".join(str(statement).split())
        if sql.startswith("SELECT request_hash, response FROM idempotency_keys"):
            self.calls.append((sql, parameters))
            return Result(self.store.keys.get((parameters["project"], parameters["key"])))
        if sql.startswith("INSERT INTO idempotency_keys"):
            self.calls.append((sql, parameters))
            entry = (parameters["project"], parameters["key"])
            assert entry not in self.store.keys, "a key must be stored only once"
            self.store.keys[entry] = {"request_hash": parameters["hash"],
                                      "response": json.loads(parameters["response"])}
            return Result(None)
        return await super().execute(statement, parameters)


@pytest.fixture
def route(monkeypatch):
    store = KeyStore()

    async def allow(engine, request, project_id, required):
        return None

    async def no_audit(*args, **kwargs):
        return None

    @asynccontextmanager
    async def scope(engine, project_id):
        yield RouteConnection(store)

    monkeypatch.setattr(routes_module, "authorize", allow)
    monkeypatch.setattr(routes_module, "project_connection", scope)
    monkeypatch.setattr(routes_module.audit, "record", no_audit)
    with TestClient(app) as client:
        app.state.engine = object()
        try:
            yield client, store
        finally:
            app.state.engine = None


def post(client, body, key="same-key-0001"):
    return client.post(f"/v1/projects/{PROJECT}/comparisons",
                       headers={"authorization": "Bearer test", "Idempotency-Key": key},
                       json=body)


BODY = {"baseline_recording_id": str(RECORDING), "candidate_run_id": str(RUN)}


def queued_in(connection):
    return [sql for sql, _ in connection.calls if sql in (JOB_SQL, COMPARISON_SQL)]


def test_a_retried_key_queues_one_comparison_and_replays_its_job(route):
    client, store = route

    responses = [post(client, BODY) for _ in range(3)]

    assert [r.status_code for r in responses] == [202, 202, 202]
    assert len({r.json()["job_id"] for r in responses}) == 1
    assert len({r.headers["location"] for r in responses}) == 1
    assert [len(queued_in(c)) for c in store.connections] == [2, 0, 0]
    assert len(store.keys) == 1


def test_the_key_is_stored_in_the_transaction_that_queued_the_comparison(route):
    client, store = route

    post(client, BODY)

    [connection] = store.connections
    statements = [sql for sql, _ in connection.calls]
    lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
    job = statements.index(JOB_SQL)
    comparison = statements.index(COMPARISON_SQL)
    key = next(i for i, sql in enumerate(statements)
               if sql.startswith("INSERT INTO idempotency_keys"))
    assert lock < job < comparison < key


def test_the_same_key_with_a_different_body_is_a_conflict(route):
    client, store = route
    assert post(client, BODY).status_code == 202

    conflict = post(client, {**BODY, "judge": "strict"})

    assert conflict.status_code == 409
    assert queued_in(store.connections[-1]) == []
    assert len(store.keys) == 1


def test_a_different_key_queues_a_separate_comparison(route):
    client, store = route

    first = post(client, BODY, key="key-one-0001")
    second = post(client, BODY, key="key-two-0001")

    assert first.json()["job_id"] != second.json()["job_id"]
    assert len(store.keys) == 2
