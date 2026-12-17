"""Durable PostgreSQL queue with bounded leases and fail-closed transitions."""

import asyncio
from datetime import timedelta
from typing import Awaitable, Callable, TypeVar
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .database import project_connection


class LeaseLost(ValueError):
    pass


Result = TypeVar("Result")


async def run_with_heartbeat(
    queue: "JobQueue", project_id: UUID, job_id: UUID, lease_token: UUID,
    process: Callable[[], Awaitable[Result]],
) -> Result:
    async def renew_lease() -> None:
        interval = min(10.0, queue.lease_duration.total_seconds() / 3)
        while True:
            await asyncio.sleep(interval)
            await queue.heartbeat(project_id, job_id, lease_token)

    process_task = asyncio.create_task(process())
    heartbeat_task = asyncio.create_task(renew_lease())
    try:
        done, _ = await asyncio.wait(
            {process_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED)
        if process_task not in done:
            process_task.cancel()
            await asyncio.gather(process_task, return_exceptions=True)
            await heartbeat_task
        return await process_task
    finally:
        for task in (process_task, heartbeat_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(process_task, heartbeat_task, return_exceptions=True)


async def _reopen_seal_run(connection, project_id: UUID, job_id: UUID) -> None:
    result = await connection.execute(text("""
        UPDATE runs SET capture_status = 'open'
        FROM seal_requests
        WHERE runs.project_id = :project AND runs.capture_status = 'sealing'
          AND seal_requests.project_id = runs.project_id
          AND seal_requests.run_id = runs.id AND seal_requests.job_id = :job
    """), {"project": project_id, "job": job_id})
    if result.rowcount:
        await connection.execute(text("""
            DELETE FROM seal_requests WHERE project_id = :project AND job_id = :job
        """), {"project": project_id, "job": job_id})


async def claim_success(connection, project_id: UUID, job_id: UUID, lease_token: UUID,
                        result_url: str | None = None) -> None:
    result = await connection.execute(text("""
        UPDATE jobs SET status = 'succeeded', outcome = 'succeeded',
          finished_at = clock_timestamp(), result_url = :url,
          lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
        WHERE project_id = :project AND id = :id AND lease_token = :token
          AND status = 'running' AND lease_expires_at > clock_timestamp()
    """), {"project": project_id, "id": job_id, "token": lease_token, "url": result_url})
    if result.rowcount != 1:
        raise LeaseLost("Lease expired, was cancelled or does not belong to this worker")


async def claim_failure(connection, project_id: UUID, job_id: UUID, lease_token: UUID,
                        error: str) -> None:
    result = await connection.execute(text("""
        UPDATE jobs SET status = 'failed', outcome = 'failed', error = :error,
          finished_at = clock_timestamp(),
          lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
        WHERE project_id = :project AND id = :id AND lease_token = :token
          AND status = 'running' AND lease_expires_at > clock_timestamp()
    """), {"project": project_id, "id": job_id, "token": lease_token, "error": error})
    if result.rowcount != 1:
        raise LeaseLost("Lease expired, was cancelled or does not belong to this worker")


# The published Job resource (api/openapi.yaml). Lease and scheduling columns
# stay inside the worker: a lease token lets its holder complete the job.
JOB_FIELDS = ("id", "kind", "status", "outcome", "attempts", "error", "result_url", "created_at", "finished_at")


def job_resource(row) -> dict:
    """A job row as the published Job: only its fields, with RFC 3339 timestamps."""
    resource = {field: row[field] for field in JOB_FIELDS}
    resource["id"] = str(row["id"])
    for field in ("created_at", "finished_at"):
        if resource[field] is not None:
            resource[field] = resource[field].isoformat()
    return resource


CANCELLATION_FIELDS = ("id", "kind", "status", "outcome", "attempts", "created_at")


def cancellation_resource(row) -> dict:
    """A cancelled job row as the published JobCancellation, with an RFC 3339 created_at."""
    resource = {field: row[field] for field in CANCELLATION_FIELDS}
    resource["id"] = str(row["id"])
    resource["created_at"] = row["created_at"].isoformat()
    return resource


class JobQueue:
    def __init__(self, engine: AsyncEngine, lease_duration: timedelta):
        if lease_duration.total_seconds() <= 0:
            raise ValueError("Lease duration must be positive")
        self.engine = engine
        self.lease_duration = lease_duration

    async def create(self, project_id: UUID, job_id: UUID, kind: str, max_attempts: int = 3) -> None:
        if type(max_attempts) is not int or not 1 <= max_attempts <= 100:
            raise ValueError("Invalid retry limit")
        async with project_connection(self.engine, project_id) as connection:
            await connection.execute(text("""
                INSERT INTO jobs (id, project_id, kind, max_attempts)
                VALUES (:id, :project, :kind, :attempts)
            """), {"id": job_id, "project": project_id, "kind": kind, "attempts": max_attempts})

    async def acquire(self, project_id: UUID, lease_token: UUID):
        async with project_connection(self.engine, project_id) as connection:
            row = (await connection.execute(text("""
                UPDATE jobs SET status = 'running', attempts = attempts + 1,
                  lease_token = :token, leased_at = clock_timestamp(),
                  heartbeat_at = clock_timestamp(),
                  lease_expires_at = clock_timestamp() + (:seconds * interval '1 second'),
                  error = NULL, finished_at = NULL
                WHERE id = (
                  SELECT id FROM jobs WHERE project_id = :project AND attempts < max_attempts
                  AND (status = 'queued' OR (status = 'running'
                    AND lease_expires_at < clock_timestamp()))
                  ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1
                ) RETURNING id, status, attempts
            """), {"project": project_id, "token": lease_token,
                   "seconds": self.lease_duration.total_seconds()})).mappings().first()
            return dict(row) if row else None

    async def acquire_kind(self, project_id: UUID, lease_token: UUID, kind: str):
        async with project_connection(self.engine, project_id) as connection:
            row = (await connection.execute(text("""
                UPDATE jobs SET status = 'running', attempts = attempts + 1,
                  lease_token = :token, leased_at = clock_timestamp(),
                  heartbeat_at = clock_timestamp(),
                  lease_expires_at = clock_timestamp() + (:seconds * interval '1 second'),
                  error = NULL, finished_at = NULL
                WHERE id = (
                  SELECT id FROM jobs WHERE project_id = :project AND kind = :kind
                  AND attempts < max_attempts
                  AND (status = 'queued' OR (status = 'running'
                    AND lease_expires_at < clock_timestamp()))
                  ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1
                ) RETURNING id, status, attempts
            """), {"project": project_id, "token": lease_token, "kind": kind,
                   "seconds": self.lease_duration.total_seconds()})).mappings().first()
            return dict(row) if row else None

    async def acquire_job(self, project_id: UUID, job_id: UUID, lease_token: UUID):
        async with project_connection(self.engine, project_id) as connection:
            row = (await connection.execute(text("""
                UPDATE jobs SET status = 'running', attempts = attempts + 1,
                  lease_token = :token, leased_at = clock_timestamp(),
                  heartbeat_at = clock_timestamp(),
                  lease_expires_at = clock_timestamp() + (:seconds * interval '1 second'),
                  error = NULL, finished_at = NULL
                WHERE id = :job AND project_id = :project
                  AND (status = 'queued' OR (status = 'running'
                    AND lease_expires_at < clock_timestamp()))
                  AND attempts < max_attempts
                RETURNING id, status, attempts
            """), {"project": project_id, "job": job_id, "token": lease_token,
                   "seconds": self.lease_duration.total_seconds()})).mappings().first()
            return dict(row) if row else None

    async def heartbeat(self, project_id: UUID, job_id: UUID, lease_token: UUID) -> None:
        await self._leased_update(project_id, job_id, lease_token, """
            heartbeat_at = clock_timestamp(),
            lease_expires_at = clock_timestamp() + (:seconds * interval '1 second')
        """, {"seconds": self.lease_duration.total_seconds()})

    async def cancel_requested(self, project_id: UUID, job_id: UUID, lease_token: UUID) -> bool:
        """Whether the job this lease holds was asked to cancel; a read, not a lease renewal."""
        async with project_connection(self.engine, project_id) as connection:
            return bool((await connection.execute(text("""
                SELECT EXISTS (SELECT 1 FROM jobs
                  WHERE project_id = :project AND id = :id AND lease_token = :token
                    AND status = 'cancelling')
            """), {"project": project_id, "id": job_id, "token": lease_token})).scalar_one())

    async def complete(self, project_id: UUID, job_id: UUID, lease_token: UUID, status: str) -> None:
        if status not in {"succeeded", "failed", "cancelled"}:
            raise ValueError("Invalid terminal status")
        await self._leased_update(project_id, job_id, lease_token, """
            status = :status, outcome = :status, finished_at = clock_timestamp(),
            lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
        """, {"status": status},
            allowed_states=("running",) if status != "cancelled" else ("running", "cancelling"),
            reopen_seal=status != "succeeded")

    async def _leased_update(self, project_id, job_id, lease_token, updates, extra,
                             allowed_states=("running",), reopen_seal=False):
        async with project_connection(self.engine, project_id) as connection:
            result = await connection.execute(text(f"""
                UPDATE jobs SET {updates}
                WHERE project_id = :project AND id = :id AND lease_token = :token
                  AND status = ANY(:allowed_states)
                  AND lease_expires_at > clock_timestamp()
            """), {"project": project_id, "id": job_id, "token": lease_token,
                   "allowed_states": list(allowed_states), **extra})
            if result.rowcount != 1:
                raise LeaseLost("Lease expired or does not belong to this worker")
            if reopen_seal:
                await _reopen_seal_run(connection, project_id, job_id)

    async def release(self, project_id: UUID, job_id: UUID, lease_token: UUID,
                      error: str) -> str | None:
        async with project_connection(self.engine, project_id) as connection:
            return (await connection.execute(text("""
                UPDATE jobs SET
                  status = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END,
                  outcome = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END,
                  error = CASE WHEN status = 'cancelling' THEN error ELSE :error END,
                  finished_at = clock_timestamp(),
                  lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
                WHERE project_id = :project AND id = :id AND lease_token = :token
                  AND (status = 'cancelling' OR (status = 'running'
                    AND lease_expires_at > clock_timestamp()))
                RETURNING status
            """), {"project": project_id, "id": job_id, "token": lease_token,
                   "error": error})).scalar_one_or_none()

    async def abandon(self, project_id: UUID, job_id: UUID, error: str) -> str | None:
        """Fail a job whose processor raised before it could finish the job itself.

        The caller holds no lease token, so only a job whose lease is still live
        is touched: that lease is the one the failed processor took in this
        tick, since no other worker can claim a job before its lease expires.
        A seal job's run is reopened so it can be sealed again.
        """
        async with project_connection(self.engine, project_id) as connection:
            status = (await connection.execute(text("""
                UPDATE jobs SET
                  status = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END,
                  outcome = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE 'failed' END,
                  error = :error, finished_at = clock_timestamp(),
                  lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
                WHERE project_id = :project AND id = :id
                  AND status IN ('running', 'cancelling')
                  AND lease_expires_at > clock_timestamp()
                RETURNING status
            """), {"project": project_id, "id": job_id, "error": error})).scalar_one_or_none()
            if status is not None:
                await _reopen_seal_run(connection, project_id, job_id)
            return status

    async def recover_expired(self, project_id: UUID) -> int:
        async with project_connection(self.engine, project_id) as connection:
            rows = (await connection.execute(text("""
                UPDATE jobs
                SET status = CASE WHEN status = 'cancelling' THEN 'cancelled'
                                  WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                    outcome = CASE WHEN status = 'cancelling' THEN 'cancelled'
                                   WHEN attempts < max_attempts THEN 'interrupted' ELSE 'failed' END,
                    error = 'worker lease expired',
                    finished_at = CASE WHEN status <> 'cancelling' AND attempts < max_attempts
                                       THEN NULL ELSE clock_timestamp() END,
                    lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
                WHERE project_id = :project AND status IN ('running', 'cancelling')
                  AND lease_expires_at < clock_timestamp()
                RETURNING id, status
            """), {"project": project_id})).mappings().all()
            for row in rows:
                if row["status"] in {"failed", "cancelled"}:
                    await _reopen_seal_run(connection, project_id, row["id"])
            return len(rows)

    async def get(self, project_id: UUID, job_id: UUID) -> dict | None:
        async with project_connection(self.engine, project_id) as connection:
            row = (await connection.execute(text("""
                SELECT id, project_id, kind, status, outcome, attempts,
                       max_attempts, lease_token, lease_expires_at, result_url,
                       error, created_at, finished_at
                FROM jobs WHERE project_id = :project AND id = :job
            """), {"project": project_id, "job": job_id})).mappings().first()
            return dict(row) if row else None

    async def cancel(self, project_id: UUID, job_id: UUID) -> dict | None:
        async with project_connection(self.engine, project_id) as connection:
            existing = (await connection.execute(text("""
                SELECT status FROM jobs WHERE project_id = :project AND id = :job FOR UPDATE
            """), {"project": project_id, "job": job_id})).scalar_one_or_none()
            if existing in {"succeeded", "failed"}:
                raise LeaseLost("Finished jobs cannot be cancelled")
            if existing is None:
                return None
            row = (await connection.execute(text("""
                UPDATE jobs SET
                  status = CASE WHEN status = 'queued' THEN 'cancelled'
                                WHEN status = 'cancelled' THEN 'cancelled' ELSE 'cancelling' END,
                  outcome = CASE WHEN status = 'queued' THEN 'cancelled' ELSE outcome END,
                  finished_at = CASE WHEN status = 'queued' THEN clock_timestamp() ELSE finished_at END
                WHERE project_id = :project AND id = :job
                  AND status IN ('queued', 'running', 'cancelling', 'cancelled')
                RETURNING id, kind, status, outcome, attempts, created_at
            """), {"project": project_id, "job": job_id})).mappings().first()
            if row is not None and row["status"] == "cancelled":
                await _reopen_seal_run(connection, project_id, job_id)
            return dict(row) if row else None
