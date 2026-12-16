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
