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
