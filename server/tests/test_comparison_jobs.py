"""process_comparison and _sealed_complete against a scripted connection, no database.

The Postgres suite proves the SQL against a real schema; these pin what the job
reads, what it passes to the detector, and what it writes on each path.
"""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from anvil_server import comparisons
from anvil_server.divergence.gating import Gate
from anvil_server.jobs import LeaseLost

ENGINE = object()
PROJECT = UUID("0199b167-0000-7000-8000-0000000000a1")
JOB = UUID("0199b167-0000-7000-8000-0000000000a2")
COMPARISON = UUID("0199b167-0000-7000-8000-0000000000a3")
BASELINE = UUID("0199b167-0000-7000-8000-0000000000b1")
CANDIDATE = UUID("0199b167-0000-7000-8000-0000000000c1")


def uuid(number):
    return UUID(int=number)


class Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def scalars(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)


class Database:
    """Answers the job's statements by verb and table, and records every call."""

    def __init__(self, entry, complete=()):
        self.entry, self.complete = entry, set(complete)
        self.opened, self.statements, self.claims = [], [], []
        self.lease_lost = False

    def connection(self, engine, project_id):
        database = self

        @asynccontextmanager
        async def context():
            database.opened.append((engine, project_id))
            yield Connection(database)

        return context()

    def written(self, verb):
        return [(sql, params) for sql, params in self.statements if sql.split()[0] == verb]


class Connection:
    def __init__(self, database):
        self.database = database

    async def execute(self, statement, params):
        sql = str(statement).strip()
        self.database.statements.append((sql, params))
        verb = sql.split()[0]
        if verb == "SELECT" and "FROM comparisons" in sql:
            return Result([] if self.database.entry is None else [self.database.entry])
        if verb == "SELECT" and "FROM events WHERE" in sql:
            return Result([{"event_id": f"event-of-{params['run']}"}])
        if verb == "SELECT" and "FROM runs" in sql and "'sealed_complete'" in sql:
            return Result([run for run in params["runs"] if run in self.database.complete])
        if verb in ("UPDATE", "INSERT"):
            return Result([])
        raise AssertionError(f"unexpected statement: {sql}")


class Queue:
    instances = []

    def __init__(self, engine, lease_duration):
        self.engine, self.lease_duration = engine, lease_duration
        self.acquired, self.released = [], []
        self.acquire_result = SimpleNamespace(job_id=JOB)
        Queue.instances.append(self)

    async def acquire_job(self, project_id, job_id, lease_token):
        self.acquired.append((project_id, job_id, lease_token))
        return Queue.acquire_result

    async def release(self, project_id, job_id, lease_token, detail):
        self.released.append((project_id, job_id, lease_token, detail))


class Detector:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    def __call__(self, baseline, candidate, **kwargs):
        self.calls.append((baseline, candidate, kwargs))
        if self.error:
            raise self.error
        return SimpleNamespace(
            deterministic="fail", alignment=SimpleNamespace(confidence="high"),
            describe=lambda: {"deterministic": "fail", "findings": 2})


@pytest.fixture
def job(monkeypatch):
    def setup(entry, complete=(), *, detector=None, acquired=True, lease_lost=False):
        database = Database(entry, complete)
        detector = detector or Detector()
        counter = iter(range(1, 100))
        Queue.instances = []
        Queue.acquire_result = SimpleNamespace(job_id=JOB) if acquired else None
        aggregated = []

        def aggregate(**kwargs):
            aggregated.append(kwargs)
            return SimpleNamespace(describe=lambda: {"status": "fail"})

        async def claim_success(connection, project_id, job_id, lease_token):
            database.claims.append(("success", project_id, job_id, lease_token))
            if lease_lost:
                raise LeaseLost("lease lost")

        async def claim_failure(connection, project_id, job_id, lease_token, detail):
            database.claims.append(("failure", project_id, job_id, lease_token, detail))

        monkeypatch.setattr(comparisons, "project_connection", database.connection)
        monkeypatch.setattr(comparisons, "JobQueue", Queue)
        monkeypatch.setattr(comparisons, "new_uuid7", lambda: uuid(next(counter)))
        monkeypatch.setattr(comparisons, "compare", detector)
        monkeypatch.setattr(comparisons, "aggregate", aggregate)
        monkeypatch.setattr(comparisons, "claim_success", claim_success)
        monkeypatch.setattr(comparisons, "claim_failure", claim_failure)
        monkeypatch.setattr(comparisons, "divergence_rows", lambda comparison: [
            {"category": "changed_output", "summary": "s" * 3000, "evidence_event_ids": ["e1"]},
            {"category": "capture_gap", "summary": "run: candidate: open", "evidence_event_ids": []},
        ])
        return SimpleNamespace(database=database, detector=detector, aggregated=aggregated)

    return setup


def entry(baseline_run=BASELINE):
    return {"id": COMPARISON, "baseline_recording_id": uuid(500),
            "candidate_run_id": CANDIDATE, "baseline_run_id": baseline_run}


async def run():
    return await comparisons.process_comparison(ENGINE, PROJECT, JOB)


@pytest.mark.asyncio
async def test_a_resolved_comparison_writes_its_verdict_findings_and_claims_success(job):
    state = job(entry(), complete={BASELINE})
    assert await run() is True

    [queue] = Queue.instances
    token = uuid(1)
    assert (queue.engine, queue.lease_duration) == (ENGINE, timedelta(seconds=60))
    assert queue.acquired == [(PROJECT, JOB, token)]
    assert queue.released == []
    assert state.database.opened == [(ENGINE, PROJECT)] * 3

    selects = state.database.written("SELECT")
    assert [params for _sql, params in selects] == [
        {"project": PROJECT, "job": JOB},
        {"project": PROJECT, "run": BASELINE},
        {"project": PROJECT, "run": CANDIDATE},
        {"project": PROJECT, "runs": [BASELINE, CANDIDATE]},
    ]

    [(baseline, candidate, kwargs)] = state.detector.calls
    assert baseline == [{"event_id": f"event-of-{BASELINE}"}]
    assert candidate == [{"event_id": f"event-of-{CANDIDATE}"}]
    assert kwargs == {"baseline_complete": True, "candidate_complete": False}

    [aggregated] = state.aggregated
    assert aggregated == {"deterministic": "fail", "gate": Gate()}

    [(update_sql, update)] = state.database.written("UPDATE")
    assert update_sql.startswith("UPDATE comparisons SET deterministic = :deterministic")
    assert update == {"project": PROJECT, "comparison": COMPARISON, "deterministic": "fail",
                      "confidence": "high", "version": comparisons.REPORT_VERSION,
                      "report": json.dumps({"deterministic": "fail", "findings": 2,
                                            "outcome": {"status": "fail"}})}

    inserts = state.database.written("INSERT")
    assert all(sql.startswith("INSERT INTO comparison_divergences") for sql, _ in inserts)
    assert [params for _sql, params in inserts] == [
        {"id": uuid(2), "comparison": COMPARISON, "project": PROJECT, "ordinal": 0,
         "category": "changed_output", "summary": "s" * 2048, "evidence": json.dumps(["e1"])},
        {"id": uuid(3), "comparison": COMPARISON, "project": PROJECT, "ordinal": 1,
         "category": "capture_gap", "summary": "run: candidate: open",
         "evidence": json.dumps([])},
    ]
    assert state.database.claims == [("success", PROJECT, JOB, token)]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete,expected", [
    ((), {"baseline_complete": False, "candidate_complete": False}),
    ({CANDIDATE}, {"baseline_complete": False, "candidate_complete": True}),
    ({BASELINE, CANDIDATE}, {"baseline_complete": True, "candidate_complete": True}),
])
async def test_completeness_is_read_per_run_when_the_job_runs(job, complete, expected):
    state = job(entry(), complete=complete)
    assert await run() is True
    [(_baseline, _candidate, kwargs)] = state.detector.calls
    assert kwargs == expected


@pytest.mark.asyncio
async def test_a_job_that_cannot_be_acquired_touches_nothing(job):
    state = job(entry(), acquired=False)
    assert await run() is False
    assert state.database.opened == []
    assert state.database.claims == []
    assert state.detector.calls == []


def _failure_report(state, detail):
    [(sql, params)] = state.database.written("UPDATE")
    assert sql.startswith("UPDATE comparisons SET infrastructure = 'error'")
    assert params["job"] == JOB and params["project"] == PROJECT
    assert json.loads(params["report"])["error"] == detail
    assert state.database.claims == [("failure", PROJECT, JOB, uuid(1), detail)]
    assert state.database.written("INSERT") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [None, entry(baseline_run=None)])
async def test_missing_inputs_fail_the_job_without_comparing(job, missing):
    state = job(missing)
    assert await run() is False
    assert state.detector.calls == []
    _failure_report(state, "comparison inputs are no longer available")
    assert Queue.instances[0].released == []


@pytest.mark.asyncio
async def test_a_detector_error_fails_the_job_with_the_error_type(job):
    state = job(entry(), detector=Detector(error=KeyError("boom")))
    assert await run() is False
    _failure_report(state, "comparison failed: KeyError")
    assert Queue.instances[0].released == []


@pytest.mark.asyncio
async def test_a_lost_lease_releases_the_job_and_reports_false(job):
    state = job(entry(), complete={BASELINE, CANDIDATE}, lease_lost=True)
    assert await run() is False
    assert state.database.claims == [("success", PROJECT, JOB, uuid(1))]
    assert Queue.instances[0].released == [(PROJECT, JOB, uuid(1), "comparison lease lost")]


@pytest.mark.asyncio
async def test_sealed_complete_returns_only_the_runs_sealed_complete():
    database = Database(None, complete={BASELINE})
    found = await comparisons._sealed_complete(Connection(database), PROJECT,
                                               (BASELINE, CANDIDATE))
    assert found == {BASELINE}
    [(sql, params)] = database.statements
    assert sql.startswith("SELECT id FROM runs")
    assert "capture_status = 'sealed_complete'" in sql
    assert params == {"project": PROJECT, "runs": [BASELINE, CANDIDATE]}
