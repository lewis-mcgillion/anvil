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


def test_job_resource_publishes_only_job_fields_with_rfc3339_times():
    from datetime import datetime, timezone
    from uuid import UUID

    from anvil_server.jobs import job_resource

    job_id = UUID("0199b167-0000-7000-8000-0000000000aa")
    created = datetime(2026, 12, 15, 11, 45, 30, 316913, tzinfo=timezone.utc)
    row = {
        "id": job_id, "project_id": UUID(int=1), "kind": "seal", "status": "running", "outcome": "none",
        "attempts": 1, "max_attempts": 3, "lease_token": UUID(int=2), "lease_expires_at": created,
        "result_url": None, "error": None, "created_at": created, "finished_at": None,
    }

    assert job_resource(row) == {
        "id": "0199b167-0000-7000-8000-0000000000aa", "kind": "seal", "status": "running", "outcome": "none",
        "attempts": 1, "error": None, "result_url": None,
        "created_at": "2026-12-15T11:45:30.316913+00:00", "finished_at": None,
    }
    finished = job_resource({**row, "status": "failed", "error": "boom", "result_url": "/x",
                             "finished_at": datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)})
    assert (finished["error"], finished["result_url"], finished["finished_at"]) == (
        "boom", "/x", "2026-12-15T12:00:00+00:00")


def test_cancellation_resource_carries_job_identity_with_rfc3339_time():
    from datetime import datetime, timezone
    from uuid import UUID

    from anvil_server.jobs import cancellation_resource

    created = datetime(2026, 12, 15, 11, 45, 30, 316913, tzinfo=timezone.utc)
    row = {
        "id": UUID("0199b167-0000-7000-8000-0000000000ab"), "kind": "export", "status": "cancelled",
        "outcome": "cancelled", "attempts": 0, "created_at": created, "lease_token": UUID(int=2),
    }

    assert cancellation_resource(row) == {
        "id": "0199b167-0000-7000-8000-0000000000ab", "kind": "export", "status": "cancelled",
        "outcome": "cancelled", "attempts": 0, "created_at": "2026-12-15T11:45:30.316913+00:00",
    }


class _Result:
    def __init__(self, value=None, rowcount=0):
        self.value, self.rowcount = value, rowcount

    def scalar_one_or_none(self):
        return self.value

    def mappings(self):
        return self

    def first(self):
        return self.value


class _Connection:
    """Answers each statement with the next scripted result and records what ran."""

    def __init__(self, results):
        self.results = list(results)
        self.statements = []

    async def execute(self, statement, params=None):
        self.statements.append((" ".join(str(statement).split()), params))
        return self.results.pop(0)


class _Engine:
    def __init__(self, connection):
        self.connection = connection

    def begin(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def transaction():
            yield self.connection

        return transaction()


_CANCEL_SELECT = "SELECT status FROM jobs WHERE project_id = :project AND id = :job FOR UPDATE"
_CANCEL_UPDATE = (
    "UPDATE jobs SET "
    "status = CASE WHEN status = 'queued' THEN 'cancelled' "
    "WHEN status = 'cancelled' THEN 'cancelled' ELSE 'cancelling' END, "
    "outcome = CASE WHEN status = 'queued' THEN 'cancelled' ELSE outcome END, "
    "finished_at = CASE WHEN status = 'queued' THEN clock_timestamp() ELSE finished_at END "
    "WHERE project_id = :project AND id = :job "
    "AND status IN ('queued', 'running', 'cancelling', 'cancelled') "
    "RETURNING id, kind, status, outcome, attempts, created_at"
)


def _cancel(results):
    from types import MappingProxyType
    from uuid import uuid4

    project, job = uuid4(), uuid4()
    connection = _Connection([_Result()] + [
        _Result(MappingProxyType(value) if isinstance(value, dict) else value, rowcount) for value, rowcount in results
    ])
    return JobQueue(_Engine(connection), timedelta(seconds=1)), connection, project, job


def _cancelled_row(job, status):
    from datetime import datetime, timezone

    return {"id": job, "kind": "seal", "status": status, "outcome": "cancelled" if status == "cancelled" else None,
            "attempts": 1, "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc)}


@pytest.mark.asyncio
async def test_cancel_of_a_queued_job_returns_the_cancelled_job_and_reopens_its_run():
    queue, connection, project, job = _cancel([])
    row = _cancelled_row(job, "cancelled")
    connection.results += [_Result("queued"), _Result(row), _Result(rowcount=1), _Result()]

    cancelled = await queue.cancel(project, job)

    assert type(cancelled) is dict and cancelled == row
    keys = {"project": project, "job": job}
    assert connection.statements[0] == ("SELECT set_config('anvil.project_id', :project_id, true)",
                                        {"project_id": str(project)})
    assert connection.statements[1] == (_CANCEL_SELECT, keys)
    assert connection.statements[2] == (_CANCEL_UPDATE, keys)
    assert connection.statements[3][0].startswith("UPDATE runs SET capture_status = 'open'")
    assert connection.statements[3][1] == keys
    assert connection.statements[4] == ("DELETE FROM seal_requests WHERE project_id = :project AND job_id = :job", keys)
    assert connection.results == []


@pytest.mark.asyncio
async def test_cancel_of_a_running_job_marks_it_cancelling_without_reopening_the_run():
    queue, connection, project, job = _cancel([])
    row = _cancelled_row(job, "cancelling")
    connection.results += [_Result("running"), _Result(row)]

    assert await queue.cancel(project, job) == row
    assert [sql for sql, _ in connection.statements[1:]] == [_CANCEL_SELECT, _CANCEL_UPDATE]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["succeeded", "failed"])
async def test_cancel_of_a_finished_job_is_refused_before_any_update(status):
    queue, connection, project, job = _cancel([(status, 0)])

    with pytest.raises(LeaseLost, match="Finished jobs cannot be cancelled"):
        await queue.cancel(project, job)
    assert [sql for sql, _ in connection.statements[1:]] == [_CANCEL_SELECT]


@pytest.mark.asyncio
async def test_cancel_of_an_unknown_job_returns_none_without_updating():
    queue, connection, project, job = _cancel([(None, 0)])

    assert await queue.cancel(project, job) is None
    assert [sql for sql, _ in connection.statements[1:]] == [_CANCEL_SELECT]


@pytest.mark.asyncio
async def test_cancel_returns_none_when_the_update_matches_no_row():
    queue, connection, project, job = _cancel([("cancelling", 0), (None, 0)])

    assert await queue.cancel(project, job) is None
    assert [sql for sql, _ in connection.statements[1:]] == [_CANCEL_SELECT, _CANCEL_UPDATE]


class _AbandonResult:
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
        return _AbandonResult(returned_status)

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
