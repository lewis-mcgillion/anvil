import asyncio
import os
import time
from datetime import timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .capture import seal_run
from .comparisons import process_comparison
from .database import engine_for, project_connection, worker_database_limits
from .identifiers import new_uuid7
from .deletion import process_deletion
from .exports import process_export
from .jobs import JobQueue, LeaseLost, run_with_heartbeat
from .reexecutions import process_reexecution
from .retention import sweep_retention
from .suite_runs import process_suite_run


async def process_seal(engine: AsyncEngine, project_id: UUID, job_id: UUID) -> bool:
    queue = JobQueue(engine, timedelta(seconds=30))
    token = new_uuid7()
    if await queue.acquire_job(project_id, job_id, token) is None:
        return False

    async def seal() -> bool:
        async with project_connection(engine, project_id) as connection:
            entry = (await connection.execute(text("""
                SELECT run_id, acknowledge_incomplete FROM seal_requests
                WHERE project_id = :project AND job_id = :job
            """), {"project": project_id, "job": job_id})).mappings().first()
        if entry is None:
            await queue.complete(project_id, job_id, token, "failed")
            return False
        await seal_run(
            engine, project_id, entry["run_id"],
            entry["acknowledge_incomplete"], from_worker=True,
            job_id=job_id, lease_token=token)
        return True

    try:
        return await run_with_heartbeat(queue, project_id, job_id, token, seal)
    except LeaseLost:
        return False
    except ValueError:
        async with project_connection(engine, project_id) as connection:
            await connection.execute(text("""
                UPDATE jobs SET error = 'sealing validation failed'
                WHERE id = :job AND project_id = :project AND lease_token = :token
            """), {"job": job_id, "project": project_id, "token": token})
        try:
            await queue.complete(project_id, job_id, token, "failed")
        except ValueError:
            return False
        return False


RETENTION_SWEEP_SECONDS = 60

PROCESSORS = {"seal": process_seal, "export": process_export, "deletion": process_deletion,
              "comparison": process_comparison, "reexecution": process_reexecution,
              "suite_run": process_suite_run}


async def work_once(engine: AsyncEngine, project_id: UUID, sweep: bool = True) -> bool:
    await JobQueue(engine, timedelta(seconds=30)).recover_expired(project_id)
    if sweep:
        await sweep_retention(engine, project_id)
    async with project_connection(engine, project_id) as connection:
        # A suite run's job evaluates its cases, so it waits until every case
        # job has finished.
        job = (await connection.execute(text("""
            SELECT id, kind FROM jobs WHERE project_id = :project AND kind = ANY(:kinds)
              AND status = 'queued' AND attempts < max_attempts
              AND NOT EXISTS (
                SELECT 1 FROM suite_runs
                JOIN case_results ON case_results.project_id = suite_runs.project_id
                  AND case_results.suite_run_id = suite_runs.id
                JOIN reexecution_requests ON reexecution_requests.id = case_results.reexecution_id
                JOIN jobs AS case_jobs ON case_jobs.project_id = reexecution_requests.project_id
                  AND case_jobs.id = reexecution_requests.job_id
                WHERE suite_runs.project_id = jobs.project_id AND suite_runs.job_id = jobs.id
                  AND case_jobs.status IN ('queued', 'running', 'cancelling'))
            ORDER BY created_at, id LIMIT 1
        """), {"project": project_id, "kinds": list(PROCESSORS)})).mappings().first()
    if job is None:
        return False
    try:
        await PROCESSORS[job["kind"]](engine, project_id, job["id"])
    except Exception as error:
        # One job's unexpected failure must not stop the worker: fail that job
        # now, naming the failure class, rather than leaving it running until
        # its lease expires, and go on serving the queue.
        await JobQueue(engine, timedelta(seconds=30)).abandon(
            project_id, job["id"], f"unexpected {type(error).__name__}")
    return True


async def serve(engine: AsyncEngine, project_id: UUID, interval: float = 1.0,
                clock=time.monotonic):
    # Retention is swept on start and then at most once a minute, not on
    # every tick or before every job.
    last_sweep = None
    while True:
        now = clock()
        sweep = last_sweep is None or now - last_sweep >= RETENTION_SWEEP_SECONDS
        if sweep:
            last_sweep = now
        if not await work_once(engine, project_id, sweep=sweep):
            await asyncio.sleep(interval)


def main():
    database_url = os.environ["ANVIL_DATABASE_URL"]
    project_id = UUID(os.environ["ANVIL_WORKER_PROJECT_ID"])

    async def run():
        # Jobs read and write whole recordings, so they keep the worker's own,
        # longer database limits rather than the API's.
        engine = engine_for(database_url, worker_database_limits())
        try:
            await serve(engine, project_id)
        finally:
            await engine.dispose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
