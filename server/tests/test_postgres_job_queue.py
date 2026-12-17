"""Crash-safety drills for the PostgreSQL job queue, activated by ANVIL_TEST_DATABASE_URL."""

import asyncio
import os
import secrets
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text

from anvil_server.attempt_provenance import load_evidence, run_persisted_attempt
from anvil_server.capture import create_run, ingest, queue_seal
from anvil_server.database import project_connection
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.jobs import JobQueue, LeaseLost
from failure_drills import drill, kill_worker, postgres_version
from test_postgres_integration import engine  # noqa: F401

ORGANIZATION = UUID("0199b167-0000-7000-8000-000000000001")
SERVER_ROOT = Path(__file__).resolve().parents[1]


async def fresh_project(engine):
    project_id = new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO projects (id, organization_id, slug, name)
            VALUES (:id, :organization, :slug, 'job queue drill')
        """), {"id": project_id, "organization": ORGANIZATION,
               "slug": f"queue-{secrets.token_hex(6)}"})
    return project_id


async def expire_lease(engine, project_id, job_id):
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": project_id, "job": job_id})


async def wait_for(predicate, timeout=30.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not (result := await predicate()):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.05)
    return result


@asynccontextmanager
async def seal_worker(project_id):
    environment = {**os.environ, "ANVIL_DATABASE_URL": os.environ["ANVIL_TEST_DATABASE_URL"],
                   "ANVIL_WORKER_PROJECT_ID": str(project_id)}
    process = subprocess.Popen([sys.executable, "-m", "anvil_server.worker"],
                               cwd=SERVER_ROOT, env=environment)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


async def sealable_run(engine, project_id):
    run_id, stream_id = await create_run(engine, project_id)
    await ingest(engine, project_id, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id,
        stream_id=stream_id, sequence=0, type="run.completed",
        occurred_at=datetime.now(timezone.utc), payload={}, replay_safe=True)])
    return run_id


async def scalar(engine, project_id, sql, **params):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text(sql), {"project": project_id, **params})).scalar_one()


@pytest.mark.asyncio
async def test_heartbeat_extends_lease_expiry(engine):
    project_id = await fresh_project(engine)
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(project_id, job_id, "export")
    await queue.acquire_job(project_id, job_id, token)
    before = (await queue.get(project_id, job_id))["lease_expires_at"]
    await asyncio.sleep(0.01)
    await queue.heartbeat(project_id, job_id, token)
    assert (await queue.get(project_id, job_id))["lease_expires_at"] > before


@pytest.mark.asyncio
async def test_skip_locked_workers_claim_distinct_jobs(engine):
    project_id = await fresh_project(engine)
    queue = JobQueue(engine, timedelta(seconds=30))
    jobs = [new_uuid7(), new_uuid7()]
    for job_id in jobs:
        await queue.create(project_id, job_id, "export")
    claims = await asyncio.wait_for(asyncio.gather(
        queue.acquire(project_id, new_uuid7()),
        queue.acquire_kind(project_id, new_uuid7(), "export"),
    ), timeout=5)
    assert all(claims)
    assert {claim["id"] for claim in claims} == set(jobs)

    blocked, free = new_uuid7(), new_uuid7()
    await queue.create(project_id, blocked, "export")
    await queue.create(project_id, free, "export")
    async with project_connection(engine, project_id) as holder:
        await holder.execute(text("SELECT id FROM jobs WHERE id = :job FOR UPDATE"), {"job": blocked})
        claim = await asyncio.wait_for(queue.acquire(project_id, new_uuid7()), timeout=5)
        assert claim["id"] == free


@pytest.mark.asyncio
async def test_expired_lease_is_recovered_as_interrupted(engine):
    project_id = await fresh_project(engine)
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, stale = new_uuid7(), new_uuid7()
    await queue.create(project_id, job_id, "export")
    await queue.acquire_job(project_id, job_id, stale)
    await expire_lease(engine, project_id, job_id)
    assert await queue.recover_expired(project_id) == 1
    job = await queue.get(project_id, job_id)
    assert (job["status"], job["outcome"], job["attempts"]) == ("queued", "interrupted", 1)
    assert job["error"] == "worker lease expired"
    assert job["lease_token"] is None and job["finished_at"] is None
    with pytest.raises(LeaseLost):
        await queue.heartbeat(project_id, job_id, stale)


@pytest.mark.asyncio
async def test_exhausted_seal_lease_reopens_run(engine):
    project_id = await fresh_project(engine)
    run_id, _ = await create_run(engine, project_id)
    job_id = await queue_seal(engine, project_id, run_id)
    queue = JobQueue(engine, timedelta(seconds=30))
    token = new_uuid7()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE jobs SET max_attempts = 1 WHERE project_id = :project AND id = :job
        """), {"project": project_id, "job": job_id})
    await queue.acquire_job(project_id, job_id, token)
    await expire_lease(engine, project_id, job_id)
    assert await queue.recover_expired(project_id) == 1
    assert (await queue.get(project_id, job_id))["status"] == "failed"
    assert await scalar(engine, project_id,
                        "SELECT capture_status FROM runs WHERE id = :run", run=run_id) == "open"


@pytest.mark.asyncio
async def test_killed_seal_worker_restart_seals_once(engine, request):
    with drill("worker_crash", request.node) as evidence:
        project_id = await fresh_project(engine)
        run_id = await sealable_run(engine, project_id)
        job_id = await queue_seal(engine, project_id, run_id)
        queue = JobQueue(engine, timedelta(seconds=30))

        async with project_connection(engine, project_id) as holder:
            await holder.execute(text("SELECT id FROM runs WHERE id = :run FOR UPDATE"), {"run": run_id})
            async with seal_worker(project_id) as worker:
                claimed = await wait_for(lambda: _running(queue, project_id, job_id))
                await wait_for(lambda: _blocked_on_run_lock(engine, project_id))
                assert kill_worker(worker) == -signal.SIGKILL
        stale = claimed["lease_token"]
        assert claimed["attempts"] == 1

        await expire_lease(engine, project_id, job_id)
        assert await queue.recover_expired(project_id) == 1
        interrupted = await queue.get(project_id, job_id)
        assert (interrupted["status"], interrupted["outcome"], interrupted["attempts"]) == (
            "queued", "interrupted", 1)
        assert await scalar(engine, project_id, """
            SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run
        """, run=run_id) == 0

        restarted = time.monotonic()
        async with seal_worker(project_id):
            await wait_for(lambda: _status(queue, project_id, job_id, "succeeded"))
        evidence["restart_to_sealed_seconds"] = round(time.monotonic() - restarted, 3)
        # The lease is backdated, so the 30-second lease wait is not in the time.
        evidence["lease_expiry_backdated"] = True
        finished = await queue.get(project_id, job_id)
        assert (finished["outcome"], finished["attempts"]) == ("succeeded", 2)
        with pytest.raises(LeaseLost):
            await queue.complete(project_id, job_id, stale, "succeeded")
        recording_id = await scalar(engine, project_id, """
            SELECT id FROM recordings WHERE project_id = :project AND run_id = :run
        """, run=run_id)
        assert finished["result_url"] == f"/v1/projects/{project_id}/recordings/{recording_id}"
        assert await scalar(engine, project_id,
                            "SELECT capture_status FROM runs WHERE id = :run", run=run_id) == "sealed_complete"
        assert await scalar(engine, project_id,
                            "SELECT count(*) FROM jobs WHERE project_id = :project") == 1
        evidence.update(job_attempts=finished["attempts"], recordings=1,
                        stale_lease_completion="rejected", postgres=await postgres_version(engine))


async def _running(queue, project_id, job_id):
    job = await queue.get(project_id, job_id)
    return job if job["status"] == "running" else None


async def _status(queue, project_id, job_id, status):
    return (await queue.get(project_id, job_id))["status"] == status


async def _blocked_on_run_lock(engine, project_id):
    return await scalar(engine, project_id, """
        SELECT count(*) > 0 FROM pg_stat_activity
        WHERE datname = current_database() AND wait_event_type = 'Lock'
          AND query LIKE '%FROM runs%FOR UPDATE%'
    """)


class CrashBeforeCompletion(JobQueue):
    async def complete(self, *args):
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_interrupted_attempt_preserves_charged_evidence(engine):
    project_id = await fresh_project(engine)
    agent_id, job_id, token = new_uuid7(), new_uuid7(), new_uuid7()
    image = "anvil/runner@sha256:" + "a" * 64
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO agent_versions (id, project_id, image, entrypoint, adapter, adapter_version)
            VALUES (:id, :project, :image, '/app/agent', 'google-adk', '0.1.0')
        """), {"id": agent_id, "project": project_id, "image": image})
    queue = CrashBeforeCompletion(engine, timedelta(seconds=30))
    await queue.create(project_id, job_id, "reexecution")
    details = {"reexecution_id": "attempt", "recording_id": "recording",
               "agent_version_id": str(agent_id), "image_digest": image,
               "adapter": "google-adk", "adapter_version": "0.1.0",
               "model_mode": "live", "fixture_policy": "strict", "seed": 0,
               "budgets": {"wall_seconds": 60, "model_calls": 5, "max_spend_micro_usd": 10_000}}
    charged = {"model_calls": 1, "input_tokens": 120, "output_tokens": 30, "spend_micro_usd": 1_500}

    async def paid_call():
        return {"outcome": "succeeded", "resources": charged}

    attempt = asyncio.create_task(run_persisted_attempt(
        engine, queue, project_id, job_id, token, details, paid_call))
    evidence_query = """
        SELECT id, digest, evidence, created_at FROM attempt_evidence
        WHERE project_id = :project AND job_id = :job
    """

    async def evidence_rows():
        async with project_connection(engine, project_id) as connection:
            return (await connection.execute(text(evidence_query),
                                             {"project": project_id, "job": job_id})).mappings().all()

    before = await wait_for(evidence_rows)
    attempt.cancel()
    await asyncio.gather(attempt, return_exceptions=True)
    assert (await queue.get(project_id, job_id))["status"] == "running"

    await expire_lease(engine, project_id, job_id)
    assert await queue.recover_expired(project_id) == 1
    job = await queue.get(project_id, job_id)
    assert (job["status"], job["outcome"], job["attempts"]) == ("queued", "interrupted", 1)

    after = await evidence_rows()
    assert [dict(row) for row in after] == [dict(row) for row in before]
    assert len(after) == 1
    stored = await load_evidence(engine, project_id, job_id, after[0]["id"])
    assert stored["sha256"] == after[0]["digest"]
    assert (stored["outcome"], stored["resources"]) == ("succeeded", charged)

    retry = await JobQueue(engine, timedelta(seconds=30)).acquire_job(project_id, job_id, new_uuid7())
    assert retry["attempts"] == 2
    assert [dict(row) for row in await evidence_rows()] == [dict(row) for row in before]


@pytest.mark.asyncio
async def test_job_status_is_exactly_the_published_job_and_never_the_lease_token(engine, monkeypatch):
    import re

    import yaml
    from httpx import ASGITransport, AsyncClient

    from anvil_server.app import app
    from test_postgres_admin_contract import project_key

    contract = yaml.safe_load((SERVER_ROOT.parent / "api/openapi.yaml").read_text())
    published = set(contract["components"]["schemas"]["Job"]["properties"])
    project_id = await fresh_project(engine)
    capture = await project_key(engine, project_id, ["capture:write"])
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, lease = new_uuid7(), new_uuid7()
    await queue.create(project_id, job_id, "seal")
    assert (await queue.acquire_job(project_id, job_id, lease))["id"] == job_id
    monkeypatch.setattr(app.state, "engine", engine, raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get(f"/v1/projects/{project_id}/jobs/{job_id}", headers=capture)
        by_id = await http.get(f"/v1/jobs/{job_id}", params={"project_id": str(project_id)}, headers=capture)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == published
    assert str(lease) not in response.text
    assert (body["id"], body["kind"], body["status"], body["outcome"], body["attempts"]) == (
        str(job_id), "seal", "running", "none", 1)
    assert (body["error"], body["result_url"], body["finished_at"]) == (None, None, None)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00", body["created_at"])
    assert by_id.json() == body

    await queue.complete(project_id, job_id, lease, "succeeded")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        finished = (await http.get(f"/v1/projects/{project_id}/jobs/{job_id}", headers=capture)).json()
    assert finished["status"] == "succeeded"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00", finished["finished_at"])


@pytest.mark.asyncio
async def test_job_that_raises_a_database_error_fails_and_the_worker_keeps_serving(
        engine, monkeypatch):
    import anvil_server.worker as worker
    project_id = await fresh_project(engine)
    broken_run = await sealable_run(engine, project_id)
    healthy_run = await sealable_run(engine, project_id)
    broken_job = await queue_seal(engine, project_id, broken_run)
    healthy_job = await queue_seal(engine, project_id, healthy_run)
    real_seal_run = worker.seal_run

    async def seal_run(engine, project_id, run_id, *args, **kwargs):
        if run_id == broken_run:
            async with project_connection(engine, project_id) as connection:
                await connection.execute(text("SELECT 1 / 0"))
        return await real_seal_run(engine, project_id, run_id, *args, **kwargs)

    monkeypatch.setattr(worker, "seal_run", seal_run)
    queue = JobQueue(engine, timedelta(seconds=30))

    assert await worker.work_once(engine, project_id) is True
    failed = await queue.get(project_id, broken_job)
    assert (failed["status"], failed["outcome"]) == ("failed", "failed")
    assert failed["error"] == "unexpected DataError"
    assert failed["lease_token"] is None and failed["finished_at"] is not None
    assert await scalar(engine, project_id,
                        "SELECT capture_status FROM runs WHERE id = :run", run=broken_run) == "open"
    assert (await queue.get(project_id, healthy_job))["status"] == "queued"

    assert await worker.work_once(engine, project_id) is True
    assert (await queue.get(project_id, healthy_job))["status"] == "succeeded"
    assert await scalar(engine, project_id, "SELECT capture_status FROM runs WHERE id = :run",
                        run=healthy_run) == "sealed_complete"
    assert await worker.work_once(engine, project_id) is False


@pytest.mark.asyncio
async def test_cancel_request_is_visible_only_to_the_lease_holder(engine):
    project_id = await fresh_project(engine)
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(project_id, job_id, "reexecution")
    await queue.acquire_job(project_id, job_id, token)
    assert await queue.cancel_requested(project_id, job_id, token) is False
    before = (await queue.get(project_id, job_id))["lease_expires_at"]

    assert (await queue.cancel(project_id, job_id))["status"] == "cancelling"
    assert await queue.cancel_requested(project_id, job_id, token) is True
    assert await queue.cancel_requested(project_id, job_id, new_uuid7()) is False
    assert await queue.cancel_requested(await fresh_project(engine), job_id, token) is False
    # Polling is a read: it never renews the lease.
    assert (await queue.get(project_id, job_id))["lease_expires_at"] == before


@pytest.mark.asyncio
async def test_cancelled_running_attempt_ends_cancelled_before_its_heartbeat(engine):
    project_id = await fresh_project(engine)
    agent_id, job_id, token = new_uuid7(), new_uuid7(), new_uuid7()
    image = "anvil/runner@sha256:" + "a" * 64
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO agent_versions (id, project_id, image, entrypoint, adapter, adapter_version)
            VALUES (:id, :project, :image, '/app/agent', 'google-adk', '0.1.0')
        """), {"id": agent_id, "project": project_id, "image": image})
    queue = JobQueue(engine, timedelta(seconds=30))
    await queue.create(project_id, job_id, "reexecution")
    details = {"reexecution_id": "attempt", "recording_id": "recording",
               "agent_version_id": str(agent_id), "image_digest": image,
               "adapter": "google-adk", "adapter_version": "0.1.0",
               "model_mode": "recorded", "fixture_policy": "strict", "seed": 0,
               "budgets": {"wall_seconds": 120}}
    running = asyncio.Event()

    async def stalled_runner():
        running.set()
        await asyncio.Event().wait()

    attempt = asyncio.create_task(run_persisted_attempt(
        engine, queue, project_id, job_id, token, details, stalled_runner))
    try:
        await asyncio.wait_for(running.wait(), 10)
        cancelled = asyncio.get_running_loop().time()
        assert (await queue.cancel(project_id, job_id))["status"] == "cancelling"
        # The heartbeat runs every 10 seconds; the cancel must not wait for it.
        evidence = await asyncio.wait_for(attempt, 5)
        assert asyncio.get_running_loop().time() - cancelled < 5
    finally:
        if not attempt.done():
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
    assert evidence["outcome"] == "cancelled"
    job = await queue.get(project_id, job_id)
    assert (job["status"], job["outcome"], job["lease_token"], job["error"]) == (
        "cancelled", "cancelled", None, None)
    assert await scalar(engine, project_id, """
        SELECT array_agg(evidence->>'outcome') FROM attempt_evidence
        WHERE project_id = :project AND job_id = :job
    """, job=job_id) == ["cancelled"]
