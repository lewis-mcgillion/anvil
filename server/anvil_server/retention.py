from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .database import project_connection
from .identifiers import new_uuid7


# A run expires when coalesce(finished_at, created_at) is before the window,
# written as two plain-column ranges so the partial indexes runs_retention_finished
# and runs_retention_unfinished (0018_retention_index) bound the scan even under
# row-level security, which keeps an expression from bounding one. The window
# is read once, and now() is stable where clock_timestamp() is not, so
# unexpired sealed runs are never visited.
EXPIRED_RUNS_SQL = """
    SELECT runs.id FROM runs
    WHERE runs.project_id = :project
      AND runs.capture_status IN ('sealed_complete', 'sealed_incomplete')
      AND NOT runs.retention_hold
      AND (runs.finished_at < now() - (SELECT retention_days FROM projects WHERE id = :project) * interval '1 day'
           OR (runs.finished_at IS NULL
               AND runs.created_at < now() - (SELECT retention_days FROM projects WHERE id = :project)
                                             * interval '1 day'))
      AND NOT EXISTS (
        SELECT 1 FROM deletion_requests
        WHERE deletion_requests.project_id = runs.project_id
          AND deletion_requests.target_kind = 'run'
          AND deletion_requests.target_id = runs.id)
    ORDER BY runs.created_at, runs.id LIMIT :limit
"""


# The worker sweeps at most once a minute, so one sweep queues the whole
# backlog: batches of `limit` runs, each in its own short transaction, until a
# batch comes back short. max_batches bounds a single pass (10,000 runs at the
# defaults); anything beyond it is picked up by the next sweep.
async def sweep_retention(engine: AsyncEngine, project_id: UUID, limit: int = 100,
                          max_batches: int = 100) -> int:
    queued = 0
    for _ in range(max_batches):
        found, batch_queued = await _sweep_batch(engine, project_id, limit)
        queued += batch_queued
        if found < limit:
            break
    return queued


async def _sweep_batch(engine: AsyncEngine, project_id: UUID, limit: int) -> tuple[int, int]:
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
        """), {"lock": f"retention:{project_id}"})
        expired = (await connection.execute(text(EXPIRED_RUNS_SQL),
                                            {"project": project_id, "limit": limit})).scalars().all()
        queued = 0
        for run_id in expired:
            await connection.execute(text("""
                SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))
            """), {"lock": f"deletion:{project_id}:run:{run_id}"})
            if (await connection.execute(text("""
                SELECT 1 FROM deletion_requests
                WHERE project_id = :project AND target_kind = 'run' AND target_id = :run
            """), {"project": project_id, "run": run_id})).first() is not None:
                continue
            job_id = new_uuid7()
            await connection.execute(text("""
                INSERT INTO jobs(id, project_id, kind) VALUES (:job, :project, 'deletion')
            """), {"job": job_id, "project": project_id})
            await connection.execute(text("""
                INSERT INTO deletion_requests(id, project_id, target_kind, target_id, job_id, reason)
                VALUES (:id, :project, 'run', :run, :job, 'retention')
            """), {"id": new_uuid7(), "project": project_id, "run": run_id, "job": job_id})
            queued += 1
    return len(expired), queued
