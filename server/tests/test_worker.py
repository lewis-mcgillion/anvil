"""work_once against recording collaborators, without PostgreSQL."""

from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest

import anvil_server.worker as worker

SELECT_SQL = (
    "SELECT id, kind FROM jobs WHERE project_id = :project AND kind = ANY(:kinds) "
    "AND status = 'queued' AND attempts < max_attempts "
    "AND NOT EXISTS ( "
    "SELECT 1 FROM suite_runs "
    "JOIN case_results ON case_results.project_id = suite_runs.project_id "
    "AND case_results.suite_run_id = suite_runs.id "
    "JOIN reexecution_requests ON reexecution_requests.id = case_results.reexecution_id "
    "JOIN jobs AS case_jobs ON case_jobs.project_id = reexecution_requests.project_id "
    "AND case_jobs.id = reexecution_requests.job_id "
    "WHERE suite_runs.project_id = jobs.project_id AND suite_runs.job_id = jobs.id "
    "AND case_jobs.status IN ('queued', 'running', 'cancelling')) "
    "ORDER BY created_at, id LIMIT 1"
)


class _Result:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row


def _harness(monkeypatch, job, processor=None):
    """Replace work_once's database collaborators with recorders.

    `job` is the row the selection query returns; `processor`, when given,
    serves every job kind.
    """
    log = []

    class Queue:
        def __init__(self, engine, lease_duration):
            log.append(("queue", engine, lease_duration))

        async def recover_expired(self, *args):
            log.append(("recover_expired", *args))

        async def abandon(self, *args):
            log.append(("abandon", *args))
            return "failed"

    class Connection:
        async def execute(self, statement, parameters):
            log.append(("select", " ".join(str(statement).split()), parameters))
            return _Result(job)

    @asynccontextmanager
    async def project_connection(engine, project_id):
        log.append(("connect", engine, project_id))
        yield Connection()

    async def sweep_retention(*args):
        log.append(("sweep_retention", *args))

    monkeypatch.setattr(worker, "JobQueue", Queue)
    monkeypatch.setattr(worker, "project_connection", project_connection)
    monkeypatch.setattr(worker, "sweep_retention", sweep_retention)
    if processor is not None:
        monkeypatch.setattr(worker, "PROCESSORS", {kind: processor for kind in worker.PROCESSORS})
    return log


def _preamble(engine, project_id):
    return [
        ("queue", engine, timedelta(seconds=30)),
        ("recover_expired", project_id),
        ("sweep_retention", engine, project_id),
        ("connect", engine, project_id),
        ("select", SELECT_SQL, {"project": project_id, "kinds": [
            "seal", "export", "deletion", "comparison", "reexecution", "suite_run"]}),
    ]


@pytest.mark.asyncio
async def test_work_once_reports_an_empty_queue_without_processing(monkeypatch):
    engine, project_id = object(), uuid4()
    log = _harness(monkeypatch, None)

    assert await worker.work_once(engine, project_id) is False
    assert log == _preamble(engine, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["seal", "export", "deletion", "comparison",
                                  "reexecution", "suite_run"])
async def test_work_once_runs_the_selected_jobs_processor(monkeypatch, kind):
    engine, project_id, job_id = object(), uuid4(), uuid4()
    log = _harness(monkeypatch, {"id": job_id, "kind": kind})
    processed = []

    async def processor(*args):
        processed.append((kind, *args))
        return True

    monkeypatch.setitem(worker.PROCESSORS, kind, processor)

    assert await worker.work_once(engine, project_id) is True
    assert processed == [(kind, engine, project_id, job_id)]
    assert log == _preamble(engine, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyError("run"), ZeroDivisionError()])
async def test_work_once_abandons_a_job_whose_processor_raises_and_keeps_serving(
        monkeypatch, error):
    engine, project_id, job_id = object(), uuid4(), uuid4()

    async def processor(*args):
        raise error

    log = _harness(monkeypatch, {"id": job_id, "kind": "seal"}, processor)

    assert await worker.work_once(engine, project_id) is True
    assert log == _preamble(engine, project_id) + [
        ("queue", engine, timedelta(seconds=30)),
        ("abandon", project_id, job_id, f"unexpected {type(error).__name__}"),
    ]


@pytest.mark.asyncio
async def test_work_once_does_not_swallow_cancellation(monkeypatch):
    import asyncio

    async def processor(*args):
        raise asyncio.CancelledError

    log = _harness(monkeypatch, {"id": uuid4(), "kind": "seal"}, processor)
    with pytest.raises(asyncio.CancelledError):
        await worker.work_once(object(), uuid4())
    assert not [entry for entry in log if entry[0] == "abandon"]
