from datetime import timedelta

import pytest

from anvil_server.jobs import JobQueue, LeaseLost


def test_queue_rejects_nonpositive_lease():
    with pytest.raises(ValueError):
        JobQueue(None, timedelta(seconds=0))


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts", [0, -1, True, 1.5, 101])
async def test_queue_rejects_invalid_retry_limits_before_database_access(attempts):
    queue = JobQueue(None, timedelta(seconds=1))
    with pytest.raises(ValueError, match="retry limit"):
        await queue.create(None, None, "seal", max_attempts=attempts)


@pytest.mark.asyncio
async def test_slow_export_renews_short_lease_and_publishes(monkeypatch):
    import asyncio
    from anvil_server.exports import process_export

    heartbeats = 0
    renewed = asyncio.Event()
    published = []

    class Queue:
        lease_duration = timedelta(seconds=0.03)

        def __init__(self, *args):
            pass

        async def acquire_job(self, *args):
            return {"id": args[1]}

        async def heartbeat(self, *args):
            nonlocal heartbeats
            heartbeats += 1
            if heartbeats == 2:
                renewed.set()

    async def export(*args):
        await renewed.wait()
        published.append("output")
        return True

    monkeypatch.setattr("anvil_server.exports.JobQueue", Queue)
    monkeypatch.setattr("anvil_server.exports.run_export", export)
    assert await process_export(None, None, None)
    assert heartbeats >= 2
    assert published == ["output"]


@pytest.mark.asyncio
async def test_rejected_heartbeat_aborts_export_without_publishing(monkeypatch):
    import asyncio
    from anvil_server.exports import process_export

    started = asyncio.Event()
    cancelled = asyncio.Event()
    published = []

    class Queue:
        lease_duration = timedelta(seconds=0.03)

        def __init__(self, *args):
            pass

        async def acquire_job(self, *args):
            return {"id": args[1]}

        async def heartbeat(self, *args):
            raise LeaseLost("rejected")

    async def export(*args):
        started.set()
        try:
            await asyncio.Future()
            published.append("output")
        finally:
            cancelled.set()

    monkeypatch.setattr("anvil_server.exports.JobQueue", Queue)
    monkeypatch.setattr("anvil_server.exports.run_export", export)
    assert not await asyncio.wait_for(process_export(None, None, None), 1)
    assert started.is_set() and cancelled.is_set()
    assert published == []


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


def _abandon_harness(monkeypatch, returned_status):
    """Run JobQueue.abandon against a recording connection instead of PostgreSQL."""
    from contextlib import asynccontextmanager

    calls = {"connections": [], "statements": [], "reopened": []}
    connection = object.__new__(type("Connection", (), {}))

    async def execute(statement, parameters):
        calls["statements"].append((" ".join(str(statement).split()), parameters))
        return _Result(returned_status)

    connection.execute = execute

    @asynccontextmanager
    async def project_connection(engine, project_id):
        calls["connections"].append((engine, project_id))
        yield connection

    async def reopen_seal_run(*args):
        calls["reopened"].append(args)

    monkeypatch.setattr("anvil_server.jobs.project_connection", project_connection)
    monkeypatch.setattr("anvil_server.jobs._reopen_seal_run", reopen_seal_run)
    return calls, connection


ABANDON_SQL = (
    "UPDATE jobs SET "
    "status = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END, "
    "outcome = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END, "
    "error = :error, finished_at = clock_timestamp(), "
    "lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL "
    "WHERE project_id = :project AND id = :id "
    "AND status IN ('running', 'cancelling') "
    "AND lease_expires_at > clock_timestamp() "
    "RETURNING status"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_abandon_fails_a_live_leased_job_and_reopens_its_seal_run(monkeypatch, status):
    from uuid import uuid4

    calls, connection = _abandon_harness(monkeypatch, status)
    engine, project_id, job_id = object(), uuid4(), uuid4()

    result = await JobQueue(engine, timedelta(seconds=30)).abandon(
        project_id, job_id, "unexpected RuntimeError")

    assert result == status
    assert calls["connections"] == [(engine, project_id)]
    assert calls["statements"] == [(ABANDON_SQL, {
        "project": project_id, "id": job_id, "error": "unexpected RuntimeError"})]
    assert len(calls["reopened"]) == 1
    reopened_connection, reopened_project, reopened_job = calls["reopened"][0]
    assert reopened_connection is connection
    assert (reopened_project, reopened_job) == (project_id, job_id)


@pytest.mark.asyncio
async def test_abandon_leaves_a_job_without_a_live_lease_and_its_run_alone(monkeypatch):
    from uuid import uuid4

    calls, _ = _abandon_harness(monkeypatch, None)
    project_id, job_id = uuid4(), uuid4()

    assert await JobQueue(object(), timedelta(seconds=30)).abandon(
        project_id, job_id, "unexpected KeyError") is None
    assert len(calls["statements"]) == 1
    assert calls["reopened"] == []
