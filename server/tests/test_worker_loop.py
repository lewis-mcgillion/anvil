import asyncio

import pytest

from anvil_server import worker


class Stop(Exception):
    pass


def _run_idle_loop(monkeypatch, ticks, interval=1.0, busy=()):
    """Run serve() for `ticks` work_once calls on a fake clock; return which calls swept."""
    now = [0.0]
    sweeps = []

    async def work_once(engine, project_id, sweep=True):
        sweeps.append(sweep)
        if len(sweeps) == ticks:
            raise Stop
        return len(sweeps) in busy

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(worker, "work_once", work_once)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(worker.serve(None, None, interval=interval, clock=lambda: now[0]))
    return sweeps


def test_an_idle_worker_sweeps_retention_once_over_ten_ticks(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=10)

    assert sweeps == [True] + [False] * 9


def test_the_sweep_repeats_once_a_minute(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=125)

    assert [index for index, swept in enumerate(sweeps) if swept] == [0, 60, 120]
    assert worker.RETENTION_SWEEP_SECONDS == 60


def test_a_busy_worker_does_not_sweep_before_every_job(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=50, busy=range(1, 50))

    assert sweeps.count(True) == 1


def _work_once(monkeypatch, job, sweep=None):
    """Run work_once against fakes; return the calls it made and its result."""
    import contextlib
    from datetime import timedelta
    from uuid import uuid4

    calls = []
    engine, project_id = object(), uuid4()

    class Queue:
        def __init__(self, *args):
            calls.append(("queue", args))

        async def recover_expired(self, *args):
            calls.append(("recover", args))

    async def sweep_retention(*args):
        calls.append(("sweep", args))

    class Result:
        def mappings(self):
            return self

        def first(self):
            return job

    class Connection:
        async def execute(self, clause, params=None):
            calls.append(("select", " ".join(str(clause).split()), params))
            return Result()

    @contextlib.asynccontextmanager
    async def project_connection(*args):
        calls.append(("connection", args))
        yield Connection()

    def processor(kind):
        async def process(*args):
            calls.append((kind, args))
            return False
        return process

    monkeypatch.setattr(worker, "JobQueue", Queue)
    monkeypatch.setattr(worker, "sweep_retention", sweep_retention)
    monkeypatch.setattr(worker, "project_connection", project_connection)
    monkeypatch.setattr(worker, "PROCESSORS", {kind: processor(kind) for kind in worker.PROCESSORS})
    kwargs = {} if sweep is None else {"sweep": sweep}
    result = asyncio.run(worker.work_once(engine, project_id, **kwargs))
    return calls, result, engine, project_id, timedelta(seconds=30)


SELECT_JOB = (
    "SELECT id, kind FROM jobs WHERE project_id = :project AND kind = ANY(:kinds) "
    "AND status = 'queued' AND attempts < max_attempts "
    "AND NOT EXISTS ( SELECT 1 FROM suite_runs "
    "JOIN case_results ON case_results.project_id = suite_runs.project_id "
    "AND case_results.suite_run_id = suite_runs.id "
    "JOIN reexecution_requests ON reexecution_requests.id = case_results.reexecution_id "
    "JOIN jobs AS case_jobs ON case_jobs.project_id = reexecution_requests.project_id "
    "AND case_jobs.id = reexecution_requests.job_id "
    "WHERE suite_runs.project_id = jobs.project_id AND suite_runs.job_id = jobs.id "
    "AND case_jobs.status IN ('queued', 'running', 'cancelling')) "
    "ORDER BY created_at, id LIMIT 1"
)


def test_work_once_recovers_sweeps_and_runs_the_oldest_queued_job(monkeypatch):
    from uuid import uuid4

    job_id = uuid4()
    calls, result, engine, project_id, lease = _work_once(monkeypatch, {"id": job_id, "kind": "export"})

    assert result is True
    assert calls == [
        ("queue", (engine, lease)),
        ("recover", (project_id,)),
        ("sweep", (engine, project_id)),
        ("connection", (engine, project_id)),
        ("select", SELECT_JOB, {"project": project_id,
                                "kinds": ["seal", "export", "deletion", "comparison", "reexecution", "suite_run"]}),
        ("export", (engine, project_id, job_id)),
    ]


def test_work_once_without_a_sweep_skips_retention(monkeypatch):
    calls, result, *_ = _work_once(monkeypatch, None, sweep=False)

    assert result is False
    assert [call[0] for call in calls] == ["queue", "recover", "connection", "select"]


def test_work_once_with_a_sweep_and_no_job_returns_false(monkeypatch):
    calls, result, *_ = _work_once(monkeypatch, None, sweep=True)

    assert result is False
    assert [call[0] for call in calls] == ["queue", "recover", "sweep", "connection", "select"]


def test_serve_sleeps_its_default_interval_only_after_an_idle_tick(monkeypatch):
    slept, ticks = [], []

    async def work_once(engine, project_id, sweep=True):
        ticks.append(sweep)
        if len(ticks) == 4:
            raise Stop
        return len(ticks) == 2

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(worker, "work_once", work_once)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(worker.serve(None, None, clock=lambda: 0.0))

    assert slept == [1.0, 1.0]
    assert ticks == [True, False, False, False]
