"""Real PostgreSQL assertions activated by ANVIL_TEST_DATABASE_URL."""

import json
import os
import base64
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID
import secrets
import time

import pytest
import pytest_asyncio
from sqlalchemy import text

from anvil_server.database import engine_for, project_connection
from anvil_server.events import Conflict, Event, accept_batch, event_hash
from anvil_server.jobs import JobQueue, LeaseLost
from anvil_server.capture import create_run, ingest, seal_run
from anvil_server.capture import queue_seal
from anvil_server.bundles import validate_recording_archive
from anvil_server.exports import _archive as export_archive
from anvil_server.worker import process_seal
from anvil_server.deletion import process_deletion
from anvil_server import comparisons as comparisons_module
from anvil_server.comparisons import (ComparisonError, create_comparison, get_comparison,
                                      get_report, list_divergences, process_comparison)
from anvil_server.auth import issue_key, key_hash
from anvil_server.app import app
from httpx import ASGITransport, AsyncClient

from conftest import plant


@pytest.mark.asyncio
async def test_agent_version_requires_pinned_image_and_project_scope(engine):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['replay:write'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    payload = {"image": "registry.example/agent@sha256:" + "a" * 64,
               "entrypoint": "/app/agent", "adapter": "adk", "adapter_version": "1"}
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = f"/v1/projects/{PROJECT}/agent-versions"
        invalid = await client.post(url, json={**payload, "image": "registry.example/agent:latest"}, headers=headers)
        assert invalid.status_code == 400
        created = await client.post(url, json=payload, headers=headers)
        assert created.status_code == 201, created.text
        conflict = await client.post(url, json={**payload, "entrypoint": "/app/other"}, headers=headers)
        assert conflict.status_code == 409
        repeated = await client.post(url, json=payload, headers=headers)
        assert repeated.status_code == 201, repeated.text
        assert created.json()["id"] == repeated.json()["id"]
        wrong_project = await client.post(
            "/v1/projects/0199b167-0000-7000-8000-000000000012/agent-versions",
            json=payload, headers=headers)
        assert wrong_project.status_code == 401
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM agent_versions WHERE project_id = :project AND image = :image
        """), {"project": PROJECT, "image": payload["image"]})).scalar_one() == 1


@pytest.mark.asyncio
async def test_metrics_require_read_scope_and_hide_other_projects(engine):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['metrics:read'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/v1/metrics", headers=headers)).status_code == 400
        response = await client.get("/v1/metrics", params={"project_id": str(PROJECT)}, headers=headers)
        assert response.status_code == 200, response.text
        assert 'anvil_resources{resource="runs"}' in response.text
        assert str(PROJECT) not in response.text
        assert (await client.get("/v1/metrics", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401


@pytest.mark.asyncio
async def test_archive_export_rows_cannot_cross_project(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id,
        stream_id=stream_id, sequence=0, type="run.completed",
        occurred_at=datetime.now(timezone.utc), payload={}, replay_safe=True)])
    recording = await seal_run(engine, PROJECT, run_id)
    recording_id = UUID(recording["recording_id"])
    job_id = new_uuid7()
    await JobQueue(engine, timedelta(seconds=30)).create(PROJECT, job_id, "export")
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO archive_exports(job_id, project_id, recording_id)
            VALUES (:job, :project, :recording)
        """), {"job": job_id, "project": PROJECT, "recording": recording_id})
    wrong_project = UUID("0199b167-0000-7000-8000-000000000012")
    async with project_connection(engine, wrong_project) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM archive_exports WHERE job_id = :job
        """), {"job": job_id})).scalar_one() == 0


PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")


def new_uuid7():
    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
    return UUID(int=(timestamp << 80) | (7 << 76) | (secrets.randbits(12) << 64)
                | (2 << 62) | secrets.randbits(62))


@pytest_asyncio.fixture
async def engine():
    url = os.environ.get("ANVIL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ANVIL_TEST_DATABASE_URL not configured")
    engine = engine_for(url)
    yield engine
    await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_role_enforces_unscoped_rls(engine):
    async with engine.begin() as connection:
        role = (await connection.execute(text("""
            SELECT rolname, rolsuper, rolbypassrls,
              EXISTS (
                SELECT 1 FROM pg_class
                JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
                WHERE pg_namespace.nspname = 'public' AND pg_class.relname = 'runs'
                  AND pg_class.relowner = pg_roles.oid
              ) AS owns_runs,
              EXISTS (
                SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid
              ) AS has_role_memberships
            FROM pg_roles WHERE rolname = current_user
        """))).one()
        assert tuple(role) == ("anvil_runtime", False, False, False, False)
        assert (await connection.execute(text(
            "SELECT count(*) FROM runs"))).scalar_one() == 0


@pytest.mark.asyncio
async def test_atomic_event_retry_and_conflict(engine):
    async with project_connection(engine, PROJECT) as connection:
        next_sequence = (await connection.execute(text("SELECT next_sequence FROM run_streams WHERE id = :stream"), {"stream": STREAM})).scalar_one()
    event = Event(schema_version="1", event_id=new_uuid7(),
                  run_id=RUN, stream_id=STREAM, sequence=next_sequence, type="message.created",
                  occurred_at=datetime.now(timezone.utc), payload={"message": "safe"})
    assert await accept_batch(engine, PROJECT, RUN, STREAM, [event]) == {"accepted": 1, "duplicates": 0}
    assert await accept_batch(engine, PROJECT, RUN, STREAM, [event]) == {"accepted": 0, "duplicates": 1}
    with pytest.raises(Conflict):
        await accept_batch(engine, PROJECT, RUN, STREAM, [event.model_copy(update={"payload": {"message": "changed"}})])
    async with project_connection(engine, PROJECT) as connection:
        result = (await connection.execute(text("SELECT count(*) FROM events WHERE run_id = :run"), {"run": RUN})).scalar_one()
    assert result >= 1


@pytest.mark.asyncio
async def test_durable_lease_is_exclusive(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job = new_uuid7()
    first_token = new_uuid7()
    other_token = new_uuid7()
    await queue.create(PROJECT, job, "export")
    assert (await queue.acquire_job(PROJECT, job, first_token))["id"] == job
    assert await queue.acquire_job(PROJECT, job, other_token) is None
    with pytest.raises(LeaseLost):
        await queue.complete(PROJECT, job, other_token, "succeeded")
    await queue.heartbeat(PROJECT, job, first_token)
    await queue.complete(PROJECT, job, first_token, "succeeded")
    with pytest.raises(LeaseLost):
        await queue.cancel(PROJECT, job)


@pytest.mark.asyncio
async def test_concurrent_workers_cannot_claim_same_job(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id = new_uuid7()
    await queue.create(PROJECT, job_id, "seal")
    first_token, second_token = new_uuid7(), new_uuid7()
    claims = await asyncio.gather(
        queue.acquire_job(PROJECT, job_id, first_token),
        queue.acquire_job(PROJECT, job_id, second_token),
    )
    assert sum(claim is not None for claim in claims) == 1
    job = await queue.get(PROJECT, job_id)
    assert job["attempts"] == 1
    winner = job["lease_token"]
    loser = second_token if winner == first_token else first_token
    with pytest.raises(LeaseLost):
        await queue.complete(PROJECT, job_id, loser, "succeeded")
    await queue.complete(PROJECT, job_id, winner, "succeeded")


@pytest.mark.asyncio
async def test_kind_specific_job_claim(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(PROJECT, job_id, "deletion")
    claimed = await queue.acquire_job(PROJECT, job_id, token)
    assert claimed["id"] == job_id
    await queue.complete(PROJECT, job_id, token, "cancelled")


@pytest.mark.asyncio
async def test_kind_specific_worker_recovers_expired_lease(engine):
    # acquire_kind claims the oldest seal job in the project, so the test gets
    # a project of its own: other tests and earlier runs leave seal jobs behind.
    project = new_uuid7()
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            INSERT INTO projects (id, organization_id, slug, name)
            VALUES (:project, '0199b167-0000-7000-8000-000000000001', :slug, 'Lease recovery')
        """), {"project": project, "slug": f"lease-{project}"})
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, first_token, second_token = new_uuid7(), new_uuid7(), new_uuid7()
    await queue.create(project, job_id, "seal")
    assert (await queue.acquire_kind(project, first_token, "seal"))["id"] == job_id
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": project, "job": job_id})
    claim = await queue.acquire_kind(project, second_token, "seal")
    assert claim["id"] == job_id
    assert claim["attempts"] == 2
    with pytest.raises(LeaseLost):
        await queue.complete(project, job_id, first_token, "succeeded")
    await queue.complete(project, job_id, second_token, "succeeded")


@pytest.mark.asyncio
async def test_expired_cancelled_lease_never_requeues(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(PROJECT, job_id, "seal")
    await queue.acquire_job(PROJECT, job_id, token)
    assert (await queue.cancel(PROJECT, job_id))["status"] == "cancelling"
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": PROJECT, "job": job_id})
    await queue.acquire(PROJECT, new_uuid7())
    assert (await queue.get(PROJECT, job_id))["status"] == "cancelling"
    assert await queue.recover_expired(PROJECT) >= 1
    assert (await queue.get(PROJECT, job_id))["status"] == "cancelled"
    assert await queue.acquire_job(PROJECT, job_id, new_uuid7()) is None


@pytest.mark.asyncio
async def test_cancellation_fences_worker_success_and_heartbeat(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(PROJECT, job_id, "export")
    await queue.acquire_job(PROJECT, job_id, token)
    assert (await queue.cancel(PROJECT, job_id))["status"] == "cancelling"
    with pytest.raises(LeaseLost):
        await queue.complete(PROJECT, job_id, token, "succeeded")
    with pytest.raises(LeaseLost):
        await queue.heartbeat(PROJECT, job_id, token)
    await queue.complete(PROJECT, job_id, token, "cancelled")
    assert (await queue.get(PROJECT, job_id))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_exhausted_lease_is_terminal_and_fenced(engine):
    queue = JobQueue(engine, timedelta(seconds=30))
    job_id, token = new_uuid7(), new_uuid7()
    await queue.create(PROJECT, job_id, "seal")
    await queue.acquire_job(PROJECT, job_id, token)
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            UPDATE jobs SET max_attempts = 1,
                lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": PROJECT, "job": job_id})
    await queue.recover_expired(PROJECT)
    assert (await queue.get(PROJECT, job_id))["status"] == "failed"
    with pytest.raises(LeaseLost):
        await queue.complete(PROJECT, job_id, token, "succeeded")
    assert await queue.acquire_job(PROJECT, job_id, new_uuid7()) is None


@pytest.mark.asyncio
async def test_recorded_capture_to_immutable_seal(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    # A non-UTC offset and an exponent float both read back from PostgreSQL in
    # another form, so the sealed digest must hash the stored event.
    event = Event(schema_version="1", event_id=new_uuid7(),
                  run_id=run_id, stream_id=stream_id, sequence=0,
                  type="run.completed", occurred_at=datetime.now(timezone(timedelta(hours=2))),
                  payload={"outcome": "succeeded", "score": 1e20}, replay_safe=True)
    assert (await ingest(engine, PROJECT, run_id, stream_id, [event]))["accepted"] == 1
    recording = await seal_run(engine, PROJECT, run_id)
    assert recording["manifest"]["schema_version"] == "2"
    assert recording["manifest"]["capture_completeness"] == "sealed_complete"
    assert recording["manifest"]["replay_eligibility"] == "eligible"
    async with project_connection(engine, PROJECT) as connection:
        archive = await export_archive(connection, PROJECT, UUID(recording["recording_id"]), True)
    assert validate_recording_archive(archive)[0]["manifest"] == recording["manifest"]
    with pytest.raises(Exception):
        await ingest(engine, PROJECT, run_id, stream_id, [event])


@pytest.mark.asyncio
async def test_queued_seal_rejects_new_events_and_completed_retries(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    event = Event(schema_version="1", event_id=new_uuid7(), run_id=run_id,
                  stream_id=stream_id, sequence=0, type="run.completed",
                  occurred_at=datetime.now(timezone.utc), payload={}, replay_safe=True)
    await ingest(engine, PROJECT, run_id, stream_id, [event])
    job_id = await queue_seal(engine, PROJECT, run_id)
    with pytest.raises(Conflict):
        await ingest(engine, PROJECT, run_id, stream_id, [event])
    with pytest.raises(Exception):
        await queue_seal(engine, PROJECT, run_id)
    assert await process_seal(engine, PROJECT, job_id)
    assert not await process_seal(engine, PROJECT, job_id)
    assert (await JobQueue(engine, timedelta(seconds=30)).get(PROJECT, job_id))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_seal_worker_recovers_expired_lease_without_duplicate_recording(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id,
        stream_id=stream_id, sequence=0, type="run.completed",
        occurred_at=datetime.now(timezone.utc), payload={}, replay_safe=True)])
    job_id = await queue_seal(engine, PROJECT, run_id)
    queue = JobQueue(engine, timedelta(seconds=30))
    abandoned_token = new_uuid7()
    await queue.acquire_job(PROJECT, job_id, abandoned_token)
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": PROJECT, "job": job_id})
    assert await queue.recover_expired(PROJECT) >= 1
    assert (await queue.get(PROJECT, job_id))["status"] == "queued"
    assert await process_seal(engine, PROJECT, job_id)
    with pytest.raises(LeaseLost):
        await queue.complete(PROJECT, job_id, abandoned_token, "succeeded")
    assert not await process_seal(engine, PROJECT, job_id)
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run
        """), {"project": PROJECT, "run": run_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_incomplete_seal_job_can_be_retried_with_acknowledgement(engine):
    run_id, _ = await create_run(engine, PROJECT)
    job_id = await queue_seal(engine, PROJECT, run_id)
    assert not await process_seal(engine, PROJECT, job_id)
    job = await JobQueue(engine, timedelta(seconds=30)).get(PROJECT, job_id)
    assert job["status"] == "failed"
    assert job["error"] == "sealing validation failed"
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM recordings WHERE run_id = :run
        """), {"run": run_id})).scalar_one() == 0
        assert (await connection.execute(text("""
            SELECT capture_status FROM runs WHERE id = :run
        """), {"run": run_id})).scalar_one() == "open"
    retry_job = await queue_seal(engine, PROJECT, run_id, acknowledge_incomplete=True)
    assert await process_seal(engine, PROJECT, retry_job)
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT capture_status FROM runs WHERE id = :run
        """), {"run": run_id})).scalar_one() == "sealed_incomplete"
        assert (await connection.execute(text("""
            SELECT count(*) FROM recordings WHERE run_id = :run
        """), {"run": run_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_cancelled_seal_does_not_create_recording(engine):
    run_id, _ = await create_run(engine, PROJECT)
    job_id = await queue_seal(engine, PROJECT, run_id)
    queue = JobQueue(engine, timedelta(seconds=30))
    assert (await queue.cancel(PROJECT, job_id))["status"] == "cancelled"
    assert not await process_seal(engine, PROJECT, job_id)
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM recordings WHERE run_id = :run
        """), {"run": run_id})).scalar_one() == 0
        assert (await connection.execute(text("""
            SELECT capture_status FROM runs WHERE id = :run
        """), {"run": run_id})).scalar_one() == "open"
    await queue_seal(engine, PROJECT, run_id)
    assert (await queue.cancel(PROJECT, job_id))["status"] == "cancelled"
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT capture_status FROM runs WHERE id = :run
        """), {"run": run_id})).scalar_one() == "sealing"


@pytest.mark.asyncio
async def test_http_capture_and_tenant_authorization(engine):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['capture:write'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    app.state.cursor_secret = b"0123456789abcdef0123456789abcdef"
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(f"/v1/projects/{PROJECT}/runs",
                                  json={"agent_name": "test", "adapter": "adk", "adapter_version": "1"},
                                  headers=headers)).status_code == 400
        headers["Idempotency-Key"] = str(new_uuid7())
        response = await client.post(f"/v1/projects/{PROJECT}/runs", json={"agent_name": "test", "adapter": "adk", "adapter_version": "1"}, headers=headers)
        assert response.status_code == 201, response.text
        run_id, stream_id = response.json()["id"], response.json()["stream_id"]
        retry = await client.post(f"/v1/projects/{PROJECT}/runs",
                                  json={"agent_name": "test", "adapter": "adk", "adapter_version": "1"},
                                  headers=headers)
        assert retry.status_code == 201
        assert retry.json()["id"] == run_id
        assert retry.json()["stream_id"] == stream_id
        conflict = await client.post(f"/v1/projects/{PROJECT}/runs",
                                     json={"agent_name": "different", "adapter": "adk", "adapter_version": "1"},
                                     headers=headers)
        assert conflict.status_code == 409
        async with project_connection(engine, PROJECT) as connection:
            metadata = (await connection.execute(text("""
                SELECT agent_name, adapter, adapter_version FROM runs WHERE id = :run
            """), {"run": UUID(run_id)})).one()
        assert tuple(metadata) == ("test", "adk", "1")
        event = Event(schema_version="1", event_id=new_uuid7(), run_id=UUID(run_id),
                      stream_id=UUID(stream_id), sequence=0, type="run.completed",
                      occurred_at=datetime.now(timezone.utc), payload={"ok": True}, replay_safe=True)
        response = await client.post(f"/v1/projects/{PROJECT}/runs/{run_id}/events:batch",
                                     json={"events": [event.model_dump(mode="json")]}, headers=headers)
        assert response.status_code == 200, response.text
        alias = await client.post(f"/v1/runs/{run_id}/events:batch",
                                  params={"project_id": str(PROJECT)},
                                  json={"events": [event.model_dump(mode="json")]}, headers=headers)
        assert alias.status_code == 200, alias.text
        assert alias.json()["duplicates"] == 1
        assert (await client.post(f"/v1/runs/{run_id}/events:batch",
                                  json={"events": [event.model_dump(mode="json")]}, headers=headers)).status_code == 400
        artifact_url = f"/v1/projects/{PROJECT}/runs/{run_id}/artifacts"
        artifact_bytes = f"hello {run_id}".encode()
        artifact = {"name": "capture.txt", "content_type": "text/plain",
                    "content_base64": base64.b64encode(artifact_bytes).decode()}
        uploaded = await client.post(artifact_url, json=artifact, headers=headers)
        assert uploaded.status_code == 201, uploaded.text
        assert uploaded.json()["size_bytes"] == len(artifact_bytes)
        duplicate = await client.post(artifact_url, json=artifact, headers=headers)
        assert duplicate.status_code == 201
        assert duplicate.json()["id"] == uploaded.json()["id"]
        short_artifact = f"/v1/runs/{run_id}/artifacts"
        alias_artifact = await client.post(short_artifact, params={"project_id": str(PROJECT)},
                                           json=artifact, headers=headers)
        assert alias_artifact.status_code == 201
        assert alias_artifact.json()["id"] == uploaded.json()["id"]
        assert (await client.post(short_artifact, json=artifact, headers=headers)).status_code == 400
        assert (await client.post(short_artifact, params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, json=artifact, headers=headers)).status_code == 401
        assert (await client.post(f"/v1/runs/{run_id}:seal", headers=headers)).status_code == 400
        assert (await client.post(f"/v1/runs/{run_id}:seal", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        response = await client.post(f"/v1/runs/{run_id}:seal",
                                     params={"project_id": str(PROJECT)}, headers=headers)
        assert response.status_code == 202, response.text
        assert await process_seal(engine, PROJECT, UUID(response.json()["job_id"]))
        async with project_connection(engine, PROJECT) as connection:
            manifest = (await connection.execute(text("""
                SELECT manifest FROM recordings WHERE run_id = :run
            """), {"run": UUID(run_id)})).scalar_one()
        assert manifest["replay_eligibility"] == "eligible"
        assert manifest["artifacts"][0]["name"] == "capture.txt"
        assert (await client.post(artifact_url, json=artifact, headers=headers)).status_code == 409
        other_project = UUID("0199b167-0000-7000-8000-000000000012")
        response = await client.post(f"/v1/projects/{other_project}/runs", json={"agent_name": "test", "adapter": "adk", "adapter_version": "1"}, headers=headers)
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_multi_stream_pagination_and_seal_guard(engine):
    run_id, first_stream = await create_run(engine, PROJECT)
    second_stream = new_uuid7()
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO run_streams(id, run_id, project_id, name)
            VALUES (:stream, :run, :project, 'secondary')
        """), {"stream": second_stream, "run": run_id, "project": PROJECT})
    for stream_id in (first_stream, second_stream):
        event = Event(schema_version="1", event_id=new_uuid7(), run_id=run_id,
                      stream_id=stream_id, sequence=0, type="run.completed",
                      occurred_at=datetime.now(timezone.utc), payload={"ok": True}, replay_safe=True)
        await ingest(engine, PROJECT, run_id, stream_id, [event])
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['runs:read'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    app.state.cursor_secret = b"0123456789abcdef0123456789abcdef"
    url = f"/v1/projects/{PROJECT}/runs/{run_id}/events"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {token}"}
        first = await client.get(url, params={"limit": 1}, headers=headers)
        assert first.status_code == 200, first.text
        assert (await client.get(f"/v1/runs/{run_id}/watch", headers=headers)).status_code == 400
        invalid_resume = await client.get(
            f"/v1/projects/{PROJECT}/runs/{run_id}/watch",
            headers={**headers, "Last-Event-ID": "00000000-0000-4000-8000-000000000001"})
        assert invalid_resume.status_code == 400
        assert (await client.get(f"/v1/runs/{run_id}/watch", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        alias = await client.get(f"/v1/runs/{run_id}/events",
                                 params={"project_id": str(PROJECT), "limit": 1}, headers=headers)
        assert alias.status_code == 200
        assert alias.json() == first.json()
        assert (await client.get(f"/v1/runs/{run_id}/events", headers=headers)).status_code == 400
        assert (await client.get(f"/v1/runs/{run_id}/events", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        unknown_run = new_uuid7()
        assert (await client.get(f"/v1/runs/{unknown_run}/events",
                                 params={"project_id": str(PROJECT)}, headers=headers)).status_code == 404
        cursor = first.json()["next_cursor"]
        assert cursor
        second = await client.get(url, params={"limit": 1, "cursor": cursor}, headers=headers)
        assert second.status_code == 200, second.text
        assert second.json()["next_cursor"] is None
        assert first.json()["items"][0]["event_id"] != second.json()["items"][0]["event_id"]
    await seal_run(engine, PROJECT, run_id)
    with pytest.raises(Conflict):
        await ingest(engine, PROJECT, run_id, first_stream, [event])


@pytest.mark.asyncio
async def test_admin_settings_key_lifecycle_and_recording_read(engine):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['admin', 'runs:read'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    app.state.cursor_secret = b"0123456789abcdef0123456789abcdef"
    headers = {"Authorization": f"Bearer {token}"}
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
        sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
        payload={}, replay_safe=True)])
    sealed = await seal_run(engine, PROJECT, run_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        runs = await client.get("/v1/runs", params={"project_id": str(PROJECT), "limit": 1}, headers=headers)
        assert runs.status_code == 200, runs.text
        assert runs.json()["items"][0]["recording_id"] == sealed["recording_id"]
        projects = await client.get("/v1/projects", params={"project_id": str(PROJECT)}, headers=headers)
        assert projects.status_code == 200, projects.text
        assert len(projects.json()["items"]) == 1
        assert projects.json()["items"][0]["id"] == str(PROJECT)
        assert (await client.get("/v1/projects", headers=headers)).status_code == 400
        assert (await client.get("/v1/projects", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        assert all(item["project_id"] == str(PROJECT) for item in runs.json()["items"])
        assert (await client.get("/v1/runs", params={"project_id": str(
            UUID("0199b167-0000-7000-8000-000000000012"))}, headers=headers)).status_code == 401
        assert (await client.get("/v1/runs", headers=headers)).status_code == 400
        run_response = await client.get(f"/v1/runs/{run_id}", params={"project_id": str(PROJECT)}, headers=headers)
        assert run_response.status_code == 200, run_response.text
        assert run_response.json()["id"] == str(run_id)
        assert (await client.get(f"/v1/runs/{run_id}", headers=headers)).status_code == 400
        assert (await client.get(f"/v1/runs/{run_id}", params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        recording = await client.get(f"/v1/projects/{PROJECT}/recordings/{sealed['recording_id']}", headers=headers)
        assert recording.status_code == 200, recording.text
        assert recording.json()["event_count"] == 1
        short_url = f"/v1/recordings/{sealed['recording_id']}"
        short_recording = await client.get(short_url, params={"project_id": str(PROJECT)}, headers=headers)
        assert short_recording.status_code == 200
        assert short_recording.json() == recording.json()
        export_key = str(new_uuid7())
        export_headers = {**headers, "Idempotency-Key": export_key}
        export_url = f"{short_url}/exports"
        queued_export = await client.post(export_url, params={"project_id": str(PROJECT)},
                                          json={"include_artifacts": True}, headers=export_headers)
        assert queued_export.status_code == 202, queued_export.text
        repeated_export = await client.post(export_url, params={"project_id": str(PROJECT)},
                                            json={"include_artifacts": True}, headers=export_headers)
        assert repeated_export.status_code == 202
        assert repeated_export.json()["job_id"] == queued_export.json()["job_id"]
        assert (await client.post(export_url, params={"project_id": str(PROJECT)},
                                  json={"include_artifacts": False}, headers=export_headers)).status_code == 409
        assert (await client.post(export_url, params={"project_id": str(PROJECT)},
                                  json={"redaction_profile": "unknown"},
                                  headers={**headers, "Idempotency-Key": str(new_uuid7())})).status_code == 400
        assert (await client.get(short_url, headers=headers)).status_code == 400
        assert (await client.get(short_url, params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        from anvil_server.bundles import import_bundle
        archive_response = await client.get(
            f"/v1/projects/{PROJECT}/recordings/{sealed['recording_id']}/archive", headers=headers)
        assert archive_response.status_code == 200, archive_response.text
        archive_manifest, archive_artifacts = import_bundle(archive_response.content)
        assert archive_manifest["recording"]["run_id"] == str(run_id)
        assert len(archive_manifest["recording"]["events"]) == 1
        assert archive_artifacts == {}
        projection_url = f"/v1/projects/{PROJECT}/recordings/{sealed['recording_id']}/projection"
        projection = await client.get(projection_url, headers=headers)
        assert projection.status_code == 200, projection.text
        short_projection = await client.get(f"{short_url}/projection",
                                            params={"project_id": str(PROJECT)}, headers=headers)
        assert short_projection.status_code == 200
        assert short_projection.json() == projection.json()
        assert (await client.get(f"{short_url}/projection", headers=headers)).status_code == 400
        assert len(projection.json()["state"]["events"]) == 1
        assert (await client.get(projection_url, headers=headers)).json()["canonical_hash"] == projection.json()["canonical_hash"]
        before = await client.get(projection_url, params={"before_event_id": str(
            projection.json()["state"]["events"][0]["event_id"])}, headers=headers)
        assert before.json()["state"]["events"] == []
        settings = await client.patch(f"/v1/projects/{PROJECT}", json={"retention_days": 31}, headers=headers)
        assert settings.status_code == 200, settings.text
        assert settings.json()["retention_days"] == 31
        await client.patch(f"/v1/projects/{PROJECT}", json={"retention_days": 30}, headers=headers)
        created = await client.post(f"/v1/projects/{PROJECT}/keys", json={
            "name": str(new_uuid7()), "scopes": ["capture:write"]},
            headers={**headers, "Idempotency-Key": str(new_uuid7())})
        assert created.status_code == 201, created.text
        assert created.json()["secret"].startswith("anv_")
        revoked = await client.delete(f"/v1/projects/{PROJECT}/keys/{created.json()['id']}", headers=headers)
        assert revoked.status_code == 204
        assert (await client.delete(f"/v1/projects/{PROJECT}/keys/{created.json()['id']}", headers=headers)).status_code == 204
        deletion_url = f"/v1/projects/{PROJECT}/deletions"
        deletion_payload = {"target_kind": "recording", "target_id": sealed["recording_id"]}
        deletion_headers = {**headers, "Idempotency-Key": str(new_uuid7())}
        deletion = await client.post(deletion_url, json=deletion_payload, headers=deletion_headers)
        assert deletion.status_code == 202, deletion.text
        duplicate = await client.post(deletion_url, json=deletion_payload, headers=deletion_headers)
        assert duplicate.status_code == 202
        assert duplicate.json()["job_id"] == deletion.json()["job_id"]
        status = await client.get(f"{deletion_url}/{deletion.json()['deletion_id']}", headers=headers)
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "queued"
        short_deletion = f"/v1/deletions/{deletion.json()['deletion_id']}"
        assert (await client.get(short_deletion, params={"project_id": str(PROJECT)},
                                 headers=headers)).json() == status.json()
        assert (await client.get(short_deletion, headers=headers)).status_code == 400
        assert (await client.get(short_deletion, params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        job_url = f"/v1/jobs/{deletion.json()['job_id']}"
        job_status = await client.get(job_url, params={"project_id": str(PROJECT)}, headers=headers)
        assert job_status.status_code == 200
        assert job_status.json()["status"] == "queued"
        assert (await client.get(job_url, headers=headers)).status_code == 400
        assert (await client.get(job_url, params={"project_id":
            "0199b167-0000-7000-8000-000000000012"}, headers=headers)).status_code == 401
        cancelled = await client.post(f"{job_url}:cancel", params={"project_id": str(PROJECT)}, headers=headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert (await client.post(deletion_url, json={"target_kind": "suite", "target_id": str(new_uuid7())},
                                  headers={**headers, "Idempotency-Key": str(new_uuid7())})).status_code == 404


@pytest.mark.asyncio
async def test_verified_archive_import_is_scoped_and_immutable(engine):
    import json
    from anvil_server.bundles import export_bundle, validate_recording_archive
    source_run, source_stream = await create_run(engine, PROJECT)
    event = Event(schema_version="1", event_id=new_uuid7(), run_id=source_run,
                  stream_id=source_stream, sequence=0, type="run.completed",
                  occurred_at=datetime.now(timezone.utc), payload={"message": "safe"}, replay_safe=True)
    await ingest(engine, PROJECT, source_run, source_stream, [event])
    sealed = await seal_run(engine, PROJECT, source_run)
    recording = {"schema_version": "1", "run_id": str(source_run), "manifest": sealed["manifest"],
                 "manifest_sha256": __import__("hashlib").sha256(json.dumps(
                     sealed["manifest"], sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                 "events": [event.model_dump(mode="json")]}
    recording["events_sha256"] = __import__("hashlib").sha256(json.dumps(
        recording["events"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    archive = export_bundle(sealed["recording_id"], {}, recording)
    assert len(validate_recording_archive(archive)[1]) == 1
    with pytest.raises(ValueError, match="integrity"):
        falsified = {**recording, "events": [{**recording["events"][0], "payload": {"changed": True}}]}
        validate_recording_archive(export_bundle(sealed["recording_id"], {}, falsified))
    import_project = UUID("0199b167-0000-7000-8000-000000000012")
    # ON CONFLICT checks the new row against the projects read policy, so scope it.
    async with project_connection(engine, import_project) as connection:
        await connection.execute(text("""
            INSERT INTO projects(id, organization_id, slug, name)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', 'import-target', 'Import target')
            ON CONFLICT (id) DO NOTHING
        """), {"id": import_project})
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, import_project) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['replay:write'])
        """), {"id": key_id, "project": import_project, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/v1/projects/{import_project}/imports:verified",
                                     json={"archive_base64": base64.b64encode(archive).decode()},
                                     headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403, response.text
    async with project_connection(engine, import_project) as connection:
        count = (await connection.execute(text("""
            SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run
        """), {"project": import_project, "run": source_run})).scalar_one()
        assert count == 0
    from anvil_server.sealing import seal
    imported_run, imported_stream, imported_event = new_uuid7(), new_uuid7(), new_uuid7()
    imported = Event(schema_version="1", event_id=imported_event, run_id=imported_run,
                     stream_id=imported_stream, sequence=0, type="run.completed",
                     occurred_at=datetime.now(timezone.utc), payload={"safe": True}, replay_safe=True)
    summary = [{"event_id": str(imported_event), "stream_id": str(imported_stream),
                "sequence": 0, "type": "run.completed", "parent_event_ids": [],
                "invocation_id": None, "replay_safe": True}]
    imported_manifest = seal(str(imported_run), str(import_project), summary,
                             [{"stream_id": str(imported_stream), "terminal": True}], [])
    imported_manifest["artifacts"] = []
    prepared = {"schema_version": "1", "run_id": str(imported_run),
                "manifest": imported_manifest, "events": [imported.model_dump(mode="json")]}
    prepared["manifest_sha256"] = __import__("hashlib").sha256(json.dumps(
        imported_manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    prepared["events_sha256"] = __import__("hashlib").sha256(json.dumps(
        prepared["events"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    archive = export_bundle(str(new_uuid7()), {}, prepared)
    unsafe_events = [{**prepared["events"][0],
                      "payload": {"authorization": "seeded-credential"}}]
    unsafe = {**prepared, "events": unsafe_events}
    unsafe["events_sha256"] = __import__("hashlib").sha256(json.dumps(
        unsafe_events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    unsafe_archive = export_bundle(str(new_uuid7()), {}, unsafe)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/v1/projects/{import_project}/imports:verified",
                                     json={"archive_base64": base64.b64encode(unsafe_archive).decode()},
                                     headers={"Authorization": "Bearer " + token})
        assert response.status_code == 400, response.text
        async with project_connection(engine, import_project) as connection:
            assert (await connection.execute(text(
                "SELECT count(*) FROM events WHERE run_id = :run"), {"run": imported_run})).scalar_one() == 0
            assert (await connection.execute(text(
                "SELECT count(*) FROM recordings WHERE run_id = :run"), {"run": imported_run})).scalar_one() == 0
        response = await client.post(f"/v1/projects/{import_project}/imports:verified",
                                     json={"archive_base64": base64.b64encode(archive).decode()},
                                     headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 201, response.text
        assert response.json()["run_id"] == str(imported_run)
        retry = await client.post(f"/v1/projects/{import_project}/imports:verified",
                                  json={"archive_base64": base64.b64encode(archive).decode()},
                                  headers={"Authorization": f"Bearer {token}"})
        assert retry.status_code == 409
    async with project_connection(engine, import_project) as connection:
        imported_row = (await connection.execute(text(
            "SELECT content_hash FROM events WHERE run_id = :run"), {"run": imported_run})).one()
        assert imported_row.content_hash == event_hash(imported)
        recording_row = (await connection.execute(text(
            "SELECT sha256_hash FROM recordings WHERE run_id = :run"), {"run": imported_run})).one()
        assert recording_row.sha256_hash == prepared["manifest_sha256"]


@pytest.mark.asyncio
async def test_run_creation_idempotency(engine):
    from anvil_server.capture import CaptureConflict
    key = str(new_uuid7())
    first = await create_run(engine, PROJECT, idempotency_key=key, request_hash="a" * 64)
    assert await create_run(engine, PROJECT, idempotency_key=key, request_hash="a" * 64) == first
    with pytest.raises(CaptureConflict):
        await create_run(engine, PROJECT, idempotency_key=key, request_hash="b" * 64)


def _tool_events(run_id, stream_id, *, arguments):
    """A minimal run that makes one tool call, for comparison tests."""
    invocation = new_uuid7()
    common = {"schema_version": "1", "run_id": run_id, "stream_id": stream_id,
              "occurred_at": datetime.now(timezone.utc), "replay_safe": True,
              "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
              "span_id": "10f067aa0ba902b8"}
    request_id = new_uuid7()
    return [
        Event(**common, event_id=new_uuid7(), sequence=0, type="run.started",
              payload={"agent": {"name": "demo"}}),
        Event(**common, event_id=request_id, sequence=1, type="tool.requested",
              invocation_id=invocation,
              payload={"tool_name": "inventory.lookup", "arguments": arguments,
                       "redactions": [], "replay_safe": True}),
        Event(**common, event_id=new_uuid7(), sequence=2, type="tool.completed",
              invocation_id=invocation, parent_event_ids=[request_id],
              payload={"tool_name": "inventory.lookup", "arguments": arguments,
                       "result": {"stock": 1}, "redactions": [], "replay_safe": True}),
        Event(**common, event_id=new_uuid7(), sequence=3, type="run.completed",
              payload={"outcome": "succeeded"}),
    ]


async def _sealed_baseline(engine, arguments):
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id,
                 _tool_events(run_id, stream_id, arguments=arguments))
    recording = await seal_run(engine, PROJECT, run_id)
    return UUID(recording["recording_id"])


@pytest.mark.asyncio
async def test_a_comparison_detects_changed_arguments_and_pages_its_findings(engine):
    """ANVIL-046: queue, resolve, read and page a real comparison."""
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    await seal_run(engine, PROJECT, candidate_run)

    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    comparison_id, job_id = queued["comparison_id"], queued["job_id"]

    # Before the work runs, the comparison must not read as a pass.
    pending = await get_comparison(engine, PROJECT, comparison_id)
    assert pending["deterministic"] == "inconclusive"
    assert pending["judge"] == "not_run"
    assert pending["status"] == "queued"

    assert await process_comparison(engine, PROJECT, job_id)
    resolved = await get_comparison(engine, PROJECT, comparison_id)
    assert resolved["deterministic"] == "fail"
    assert resolved["infrastructure"] == "ok"
    assert resolved["status"] == "succeeded"

    page, cursor = await list_divergences(engine, PROJECT, comparison_id, limit=1)
    assert [row["category"] for row in page] == ["changed_tool_args"]
    assert page[0]["evidence_event_ids"]
    # The summary locates the finding without republishing recorded values.
    assert "XYZ" not in page[0]["summary"] and "ABC" not in page[0]["summary"]

    report = await get_report(engine, PROJECT, comparison_id)
    assert report["report_version"] and report["outcome"]["outcome"] != "pass"


@pytest.mark.asyncio
async def test_an_identical_candidate_passes_and_has_no_findings(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"}))
    # Only complete evidence can pass (#277), so the candidate is sealed too.
    await seal_run(engine, PROJECT, candidate_run)
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    assert await process_comparison(engine, PROJECT, queued["job_id"])
    resolved = await get_comparison(engine, PROJECT, queued["comparison_id"])
    assert resolved["deterministic"] == "pass"
    page, cursor = await list_divergences(engine, PROJECT, queued["comparison_id"])
    # No findings is an empty page, not a missing resource.
    assert page == [] and cursor is None


async def _compared(engine, baseline_recording, candidate_run):
    queued = await create_comparison(engine, PROJECT, baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    assert await process_comparison(engine, PROJECT, queued["job_id"])
    resolved = await get_comparison(engine, PROJECT, queued["comparison_id"])
    page, _cursor = await list_divergences(engine, PROJECT, queued["comparison_id"], limit=100)
    gaps = [row["summary"] for row in page if row["category"] == "capture_gap"]
    return resolved, page, gaps


def _started_event(run_id, stream_id):
    return _tool_events(run_id, stream_id, arguments={"sku": "ABC"})[:1]


@pytest.mark.asyncio
async def test_an_incomplete_baseline_and_open_candidate_are_inconclusive(engine):
    baseline_run, baseline_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, baseline_run, baseline_stream,
                 _started_event(baseline_run, baseline_stream))
    sealed = await seal_run(engine, PROJECT, baseline_run, acknowledge_incomplete=True)
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _started_event(candidate_run, candidate_stream))

    resolved, _page, gaps = await _compared(engine, UUID(sealed["recording_id"]), candidate_run)
    assert resolved["status"] == "succeeded"
    assert resolved["deterministic"] == "inconclusive"
    assert resolved["infrastructure"] == "ok"
    assert any(gap.startswith("run: baseline:") for gap in gaps)
    assert any(gap.startswith("run: candidate:") for gap in gaps)


@pytest.mark.asyncio
async def test_an_open_candidate_is_inconclusive_with_a_gap_for_the_candidate_only(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"}))

    resolved, _page, gaps = await _compared(engine, baseline_recording, candidate_run)
    assert resolved["deterministic"] == "inconclusive"
    assert gaps and all(gap.startswith("run: candidate:") for gap in gaps)


@pytest.mark.asyncio
async def test_a_real_difference_still_fails_against_an_incomplete_baseline(engine):
    baseline_run, baseline_stream = await create_run(engine, PROJECT)
    events = _tool_events(baseline_run, baseline_stream, arguments={"sku": "ABC"})
    events[-1] = events[-1].model_copy(update={"payload": {"outcome": "succeeded", "output": "a"}})
    await ingest(engine, PROJECT, baseline_run, baseline_stream, events)
    sealed = await seal_run(engine, PROJECT, baseline_run, acknowledge_incomplete=True)
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    events = _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"})
    events[-1] = events[-1].model_copy(update={"payload": {"outcome": "succeeded", "output": "b"}})
    await ingest(engine, PROJECT, candidate_run, candidate_stream, events)
    await seal_run(engine, PROJECT, candidate_run)

    resolved, page, _gaps = await _compared(engine, UUID(sealed["recording_id"]), candidate_run)
    assert resolved["deterministic"] == "fail"
    assert "changed_output" in [row["category"] for row in page]


def _chained_tool_events(run_id, stream_id, calls):
    """A run of ``calls`` sequential tool calls, each caused by the previous result."""
    common = {"schema_version": "1", "run_id": run_id, "stream_id": stream_id,
              "occurred_at": datetime.now(timezone.utc), "replay_safe": True}
    events = [Event(**common, event_id=new_uuid7(), sequence=0, type="run.started",
                    payload={"agent": {"name": "demo"}})]
    for number in range(calls):
        invocation, request_id = new_uuid7(), new_uuid7()
        events.append(Event(**common, event_id=request_id, sequence=len(events),
                            type="tool.requested", invocation_id=invocation,
                            parent_event_ids=[events[-1].event_id],
                            payload={"tool_name": "step", "arguments": {"n": number}}))
        events.append(Event(**common, event_id=new_uuid7(), sequence=len(events),
                            type="tool.completed", invocation_id=invocation,
                            parent_event_ids=[request_id],
                            payload={"tool_name": "step", "result": {"n": number}}))
    events.append(Event(**common, event_id=new_uuid7(), sequence=len(events), type="run.completed",
                        parent_event_ids=[events[-1].event_id], payload={"outcome": "succeeded"}))
    return events


async def _sealed_chained_run(engine, calls):
    run_id, stream_id = await create_run(engine, PROJECT)
    events = _chained_tool_events(run_id, stream_id, calls)
    for start in range(0, len(events), 500):
        await ingest(engine, PROJECT, run_id, stream_id, events[start:start + 500])
    return run_id, await seal_run(engine, PROJECT, run_id)


@pytest.mark.asyncio
async def test_a_comparison_of_two_10k_event_runs_finishes_within_five_seconds(engine):
    _, baseline = await _sealed_chained_run(engine, 4999)
    candidate_run, _ = await _sealed_chained_run(engine, 4999)
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=UUID(baseline["recording_id"]),
                                     candidate_run_id=candidate_run)
    started = time.perf_counter()
    assert await process_comparison(engine, PROJECT, queued["job_id"])
    elapsed = time.perf_counter() - started
    resolved = await get_comparison(engine, PROJECT, queued["comparison_id"])
    assert resolved["status"] == "succeeded"
    assert resolved["deterministic"] == "pass"
    assert elapsed < 5, elapsed


@pytest.mark.asyncio
async def test_comparison_inputs_are_validated_before_a_job_exists(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    before = await _job_count(engine)
    with pytest.raises(ComparisonError):
        await create_comparison(engine, PROJECT,
                                baseline_recording_id=baseline_recording,
                                candidate_run_id=new_uuid7())
    with pytest.raises(ComparisonError):
        await create_comparison(engine, PROJECT, baseline_recording_id=new_uuid7(),
                                candidate_run_id=(await create_run(engine, PROJECT))[0])
    assert await _job_count(engine) == before


@pytest.mark.asyncio
async def test_a_comparison_is_invisible_to_another_project(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"}))
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    other = UUID("0199b167-0000-7000-8000-000000000012")
    assert await get_comparison(engine, other, queued["comparison_id"]) is None
    assert await list_divergences(engine, other, queued["comparison_id"]) is None


@pytest.mark.asyncio
async def test_a_second_worker_cannot_resolve_an_already_finished_comparison(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"}))
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    assert await process_comparison(engine, PROJECT, queued["job_id"])
    assert not await process_comparison(engine, PROJECT, queued["job_id"])


@pytest.mark.asyncio
async def test_a_comparison_cancelled_while_running_publishes_no_report(engine, monkeypatch):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    read_events = comparisons_module._events

    async def cancel_while_reading(connection, project_id, run_id):
        if run_id == candidate_run:
            await JobQueue(engine, timedelta(seconds=60)).cancel(PROJECT, queued["job_id"])
        return await read_events(connection, project_id, run_id)

    monkeypatch.setattr(comparisons_module, "_events", cancel_while_reading)
    assert not await process_comparison(engine, PROJECT, queued["job_id"])

    assert await get_report(engine, PROJECT, queued["comparison_id"]) is None
    assert await list_divergences(engine, PROJECT, queued["comparison_id"]) == ([], None)
    resolved = await get_comparison(engine, PROJECT, queued["comparison_id"])
    assert (resolved["status"], resolved["deterministic"]) == ("cancelled", "inconclusive")
    assert resolved["infrastructure"] == "cancelled"


@pytest.mark.asyncio
async def test_a_comparison_cancelled_over_http_reports_cancelled_infrastructure(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    token = await _key(engine, ["replay:write", "runs:read", "admin"])
    headers = {"Authorization": f"Bearer {token}"}
    params = {"project_id": str(PROJECT)}
    body = {"baseline_recording_id": str(baseline_recording), "candidate_run_id": str(candidate_run)}
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/v1/comparisons", params=params, json=body,
                                    headers={**headers, "Idempotency-Key": str(new_uuid7())})
        assert created.status_code == 202, created.text
        cancelled = await client.post(f"/v1/jobs/{created.json()['job_id']}:cancel",
                                      params=params, headers=headers)
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        comparison_id = created.headers["Location"].rsplit("/", 1)[-1]
        summary = await client.get(f"/v1/comparisons/{comparison_id}",
                                   params=params, headers=headers)
    assert summary.status_code == 200, summary.text
    resolved = summary.json()
    assert (resolved["status"], resolved["deterministic"], resolved["infrastructure"]) == (
        "cancelled", "inconclusive", "cancelled")


@pytest.mark.asyncio
async def test_a_comparison_whose_worker_crashed_reports_error_infrastructure(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    queue, token = JobQueue(engine, timedelta(seconds=60)), new_uuid7()
    assert await queue.acquire_job(PROJECT, queued["job_id"], token)
    assert await queue.release(PROJECT, queued["job_id"], token, "worker crashed") == "failed"
    resolved = await get_comparison(engine, PROJECT, queued["comparison_id"])
    assert (resolved["status"], resolved["deterministic"], resolved["infrastructure"]) == (
        "failed", "inconclusive", "error")


async def _job_count(engine):
    async with project_connection(engine, PROJECT) as connection:
        return (await connection.execute(text(
            "SELECT count(*) FROM jobs WHERE project_id = :project AND kind = 'comparison'"
        ), {"project": PROJECT})).scalar_one()


CANARY = plant("sk-canary0123456789abcdefghij")


@pytest.mark.asyncio
async def test_a_credential_never_reaches_stored_event_rows(engine):
    """ANVIL-067: the policy is applied on the write path, not on read."""
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id,
                 _tool_events(run_id, stream_id,
                              arguments={"api_key": CANARY, "sku": "ABC"}))
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT payload::text, replay_safe FROM events
            WHERE project_id = :project AND run_id = :run ORDER BY sequence
        """), {"project": PROJECT, "run": run_id})).all()
    assert rows, "the run stored no events"
    for payload, replay_safe in rows:
        assert CANARY not in payload
        if "tool_name" in payload:
            # A redacted exchange cannot be replayed: sending the placeholder
            # would fabricate evidence of a call that never happened.
            assert replay_safe is False


@pytest.mark.asyncio
async def test_an_exported_archive_carries_no_credential(engine):
    """A credential must not survive into anything handed to a third party."""
    from anvil_server.bundles import import_bundle

    recording_id = await _sealed_baseline(engine, {"api_key": CANARY, "sku": "ABC"})
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, ARRAY['runs:read'])
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token)})
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            f"/v1/projects/{PROJECT}/recordings/{recording_id}/archive", headers=headers)
    assert response.status_code == 200, response.text
    assert CANARY.encode() not in response.content
    manifest, _ = import_bundle(response.content)
    assert CANARY not in json.dumps(manifest)


async def _key(engine, scopes):
    """Issue a real API key with the given scopes for the shared project."""
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :subject, 'service')
        """), {"id": principal, "subject": str(principal)})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, '0199b167-0000-7000-8000-000000000001', :project,
              :principal, :name, :prefix, :hash, CAST(:scopes AS text[]))
        """), {"id": key_id, "project": PROJECT, "principal": principal,
               "name": str(key_id), "prefix": token[:16], "hash": key_hash(token),
               "scopes": list(scopes)})
    return token


async def _job(engine, job_id):
    """Diagnostic detail for a job that did not run, so a failure says why."""
    async with project_connection(engine, PROJECT) as connection:
        row = (await connection.execute(text("""
            SELECT status, attempts, max_attempts, error FROM jobs
            WHERE project_id = :project AND id = :job
        """), {"project": PROJECT, "job": job_id})).mappings().first()
        request = (await connection.execute(text("""
            SELECT id FROM deletion_requests WHERE project_id = :project AND job_id = :job
        """), {"project": PROJECT, "job": job_id})).first()
    return f"job={dict(row) if row else None} deletion_request={request is not None}"


async def _audit_rows(engine):
    async with project_connection(engine, PROJECT) as connection:
        return (await connection.execute(text("""
            SELECT id, kind, reason, root_ids, resource_ids, bytes FROM audit_events
            WHERE project_id = :project ORDER BY id
        """), {"project": PROJECT})).mappings().all()


@pytest.mark.asyncio
async def test_access_export_and_replay_are_audited(engine):
    """ANVIL-071: every authenticated touch of stored evidence leaves a row."""
    recording_id = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    token = await _key(engine, ["runs:read", "replay:write", "admin"])
    app.state.engine = engine
    app.state.cursor_secret = b"0123456789abcdef0123456789abcdef"
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/v1/projects/{PROJECT}"
    before = len(await _audit_rows(engine))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"{base}/recordings/{recording_id}", headers=headers)).status_code == 200
        assert (await client.get(f"{base}/recordings/{recording_id}/projection", headers=headers)).status_code == 200
        assert (await client.get(f"{base}/recordings/{recording_id}/archive", headers=headers)).status_code == 200
        queued_export = await client.post(
            f"/v1/recordings/{recording_id}/exports", params={"project_id": str(PROJECT)},
            json={"include_artifacts": False},
            headers={**headers, "Idempotency-Key": str(new_uuid7())})
        assert queued_export.status_code == 202, queued_export.text
        comparison = await client.post(
            f"{base}/comparisons",
            json={"baseline_recording_id": str(recording_id),
                  "candidate_run_id": str(candidate_run)},
            headers={**headers, "Idempotency-Key": str(new_uuid7())})
        assert comparison.status_code == 202, comparison.text
    rows = await _audit_rows(engine)
    assert len(rows) == before + 5
    recorded = {(row["kind"], row["reason"]) for row in rows[before:]}
    assert recorded == {("read", "recording_read"), ("replay", "projection_built"),
                        ("export", "archive_download"), ("export", "export_queued"),
                        ("replay", "comparison_queued")}
    for row in rows[before:]:
        assert str(recording_id) in row["root_ids"]


@pytest.mark.asyncio
async def test_an_audit_row_holds_no_prompt_or_token(engine):
    """The audit trail must not become a longer-lived copy of the evidence."""
    recording_id = await _sealed_baseline(engine, {"api_key": CANARY, "sku": "ABC"})
    token = await _key(engine, ["runs:read"])
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/projects/{PROJECT}/recordings/{recording_id}", headers=headers)
        assert response.status_code == 200
        async with project_connection(engine, PROJECT) as connection:
            manifest = (await connection.execute(text("""
                SELECT manifest FROM recordings WHERE project_id = :project AND id = :recording
            """), {"project": PROJECT, "recording": recording_id})).scalar_one()
        expected = ("eligible" if response.json()["capture_state"] == "sealed_complete"
                    and manifest.get("capture_completeness") == "sealed_complete"
                    and manifest.get("replay_eligibility") == "eligible" else "ineligible")
        assert response.json()["replay_eligibility"] == expected
    async with project_connection(engine, PROJECT) as connection:
        dumped = (await connection.execute(text("""
            SELECT coalesce(string_agg(to_jsonb(audit_events)::text, ' '), '')
            FROM audit_events WHERE project_id = :project
        """), {"project": PROJECT})).scalar_one()
    assert CANARY not in dumped
    assert token not in dumped
    assert "inventory.lookup" not in dumped


@pytest.mark.asyncio
async def test_a_deletion_destroys_the_graph_and_records_what_it_destroyed(engine):
    """ANVIL-071: deletion is carried out durably and audited, once."""
    recording_id = await _sealed_baseline(engine, {"sku": "ABC"})
    async with project_connection(engine, PROJECT) as connection:
        run_id = (await connection.execute(text("""
            SELECT run_id FROM recordings WHERE project_id = :project AND id = :recording
        """), {"project": PROJECT, "recording": recording_id})).scalar_one()
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "XYZ"}))
    comparison = await create_comparison(engine, PROJECT,
                                         baseline_recording_id=recording_id,
                                         candidate_run_id=candidate_run)
    assert await process_comparison(engine, PROJECT, comparison["job_id"])

    token = await _key(engine, ["admin", "runs:read"])
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        requested = await client.post(f"/v1/projects/{PROJECT}/deletions",
                                      json={"target_kind": "run", "target_id": str(run_id)},
                                      headers=headers)
        assert requested.status_code == 202, requested.text
        deletion_id, job_id = requested.json()["deletion_id"], requested.json()["job_id"]

        assert await process_deletion(engine, PROJECT, UUID(job_id)), await _job(engine, UUID(job_id))

        status = await client.get(f"/v1/projects/{PROJECT}/deletions/{deletion_id}",
                                  headers=headers)
        assert status.status_code == 200, status.text
        assert status.json()["status"] == "succeeded"
        audit_event_id = status.json()["audit_event_id"]
        assert audit_event_id is not None
        # The deleted recording is gone from the published read surface too.
        assert (await client.get(f"/v1/projects/{PROJECT}/recordings/{recording_id}",
                                 headers=headers)).status_code == 404

    async with project_connection(engine, PROJECT) as connection:
        for table, column, value in (("runs", "id", run_id), ("events", "run_id", run_id),
                                     ("recordings", "id", recording_id),
                                     ("comparisons", "id", comparison["comparison_id"])):
            remaining = (await connection.execute(text(
                f"SELECT count(*) FROM {table} WHERE project_id = :project AND {column} = :value"
            ), {"project": PROJECT, "value": value})).scalar_one()
            assert remaining == 0, f"{table} still holds deleted rows"
        evidence = (await connection.execute(text("""
            SELECT kind, reason, root_ids, resource_ids, bytes FROM audit_events
            WHERE project_id = :project AND id = :id
        """), {"project": PROJECT, "id": UUID(audit_event_id)})).mappings().one()
    assert evidence["kind"] == "delete"
    assert evidence["reason"] == "user_request"
    assert evidence["root_ids"] == [str(run_id)]
    assert str(recording_id) in evidence["resource_ids"]
    assert evidence["bytes"] > 0
    # The candidate run was not a target and must survive.
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM runs WHERE project_id = :project AND id = :run
        """), {"project": PROJECT, "run": candidate_run})).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_retried_deletion_does_not_delete_or_audit_twice(engine):
    recording_id = await _sealed_baseline(engine, {"sku": "ABC"})
    token = await _key(engine, ["admin"])
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        requested = await client.post(
            f"/v1/projects/{PROJECT}/deletions",
            json={"target_kind": "recording", "target_id": str(recording_id)},
            headers=headers)
    assert requested.status_code == 202, requested.text
    job_id = UUID(requested.json()["job_id"])
    assert await process_deletion(engine, PROJECT, job_id), await _job(engine, job_id)
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            UPDATE jobs SET status = 'queued', lease_token = NULL
            WHERE project_id = :project AND id = :job
        """), {"project": PROJECT, "job": job_id})
    assert await process_deletion(engine, PROJECT, job_id)
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT count(*) FROM audit_events WHERE project_id = :project AND kind = 'delete'
              AND root_ids = CAST(:root AS jsonb)
        """), {"project": PROJECT, "root": json.dumps([str(recording_id)])})).scalar_one()
    assert rows == 1


@pytest.mark.asyncio
async def test_concurrent_deletion_requests_share_one_job(engine):
    recording_id = await _sealed_baseline(engine, {"sku": "concurrent-delete"})
    token = await _key(engine, ["admin"])
    app.state.engine = engine
    url = f"/v1/projects/{PROJECT}/deletions"
    payload = {"target_kind": "recording", "target_id": str(recording_id)}
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(*(
            client.post(url, json=payload,
                        headers={**headers, "Idempotency-Key": str(new_uuid7())})
            for _ in range(2)))
    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json()["job_id"] == responses[1].json()["job_id"]


@pytest.mark.asyncio
async def test_concurrent_deletion_idempotency_key_rejects_conflicting_target(engine):
    first_id = await _sealed_baseline(engine, {"sku": "delete-first"})
    second_id = await _sealed_baseline(engine, {"sku": "delete-second"})
    token = await _key(engine, ["admin"])
    app.state.engine = engine
    url = f"/v1/projects/{PROJECT}/deletions"
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(*(
            client.post(url, json={"target_kind": "recording", "target_id": str(target_id)},
                        headers=headers)
            for target_id in (first_id, second_id)))
    assert sorted(response.status_code for response in responses) == [202, 409]
    async with project_connection(engine, PROJECT) as connection:
        count = (await connection.execute(text("""
            SELECT count(*) FROM deletion_requests WHERE project_id = :project
              AND target_id IN (:first, :second)
        """), {"project": PROJECT, "first": first_id, "second": second_id})).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_immutable_rows_can_only_be_deleted_by_a_declared_deletion(engine):
    """ANVIL-071: the deletion exception is narrow, and nothing else widens it.

    An event may be removed by a transaction that declared itself a deletion,
    and by nothing else. It may never be edited, whatever the transaction
    declared: a privacy deletion needs to destroy evidence, not rewrite it.
    """
    recording_id = await _sealed_baseline(engine, {"sku": "ABC"})
    async with project_connection(engine, PROJECT) as connection:
        run_id = (await connection.execute(text("""
            SELECT run_id FROM recordings WHERE project_id = :project AND id = :recording
        """), {"project": PROJECT, "recording": recording_id})).scalar_one()
        event_id = (await connection.execute(text("""
            SELECT event_id FROM events WHERE project_id = :project AND run_id = :run LIMIT 1
        """), {"project": PROJECT, "run": run_id})).scalar_one()

    for declaration, statement in (
        (None, "DELETE FROM events WHERE project_id = :project AND event_id = :event"),
        ("on", "UPDATE events SET replay_safe = NOT replay_safe"
               " WHERE project_id = :project AND event_id = :event"),
        ("off", "DELETE FROM events WHERE project_id = :project AND event_id = :event"),
        (None, "UPDATE recordings SET schema_version = '2'"
               " WHERE project_id = :project AND id = :recording"),
        ("on", "UPDATE recordings SET schema_version = '2'"
               " WHERE project_id = :project AND id = :recording"),
    ):
        with pytest.raises(Exception) as refused:
            async with project_connection(engine, PROJECT) as connection:
                if declaration is not None:
                    await connection.execute(
                        text(f"SET LOCAL anvil.deletion = '{declaration}'"))
                await connection.execute(text(statement), {
                    "project": PROJECT, "event": event_id, "recording": recording_id})
        assert "immutable row cannot be changed" in str(refused.value)

    # The declaration does not outlive its transaction, so a later statement
    # on the same pooled connection is refused again.
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("SET LOCAL anvil.deletion = 'on'"))
    with pytest.raises(Exception) as refused:
        async with project_connection(engine, PROJECT) as connection:
            await connection.execute(text("""
                DELETE FROM events WHERE project_id = :project AND event_id = :event
            """), {"project": PROJECT, "event": event_id})
    assert "immutable row cannot be changed" in str(refused.value)

    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM events WHERE project_id = :project AND event_id = :event
        """), {"project": PROJECT, "event": event_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_comparison_of_uncanonical_integers_reports_why_it_failed(engine):
    arguments = {"user_id": 1152921504606846976}
    baseline_recording = await _sealed_baseline(engine, arguments)
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments=arguments))
    queued = await create_comparison(engine, PROJECT,
                                     baseline_recording_id=baseline_recording,
                                     candidate_run_id=candidate_run)
    assert not await process_comparison(engine, PROJECT, queued["job_id"])
    report = await get_report(engine, PROJECT, queued["comparison_id"])
    assert report["error"].startswith("comparison failed: CanonicalizationError")
    assert "integer" in report["error"]
    assert "1152921504606846976" not in report["error"]


@pytest.mark.asyncio
async def test_concurrent_comparison_retries_with_one_key_create_one_comparison(engine):
    baseline_recording = await _sealed_baseline(engine, {"sku": "ABC"})
    candidate_run, candidate_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, candidate_run, candidate_stream,
                 _tool_events(candidate_run, candidate_stream, arguments={"sku": "ABC"}))
    token = await _key(engine, ["replay:write"])
    key = "same-key-" + new_uuid7().hex[:12]
    body = {"baseline_recording_id": str(baseline_recording), "candidate_run_id": str(candidate_run)}
    url = f"/v1/projects/{PROJECT}/comparisons"
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    app.state.engine = engine

    async def count():
        async with project_connection(engine, PROJECT) as connection:
            return (await connection.execute(text("""
                SELECT count(*) FROM comparisons
                WHERE project_id = :project AND candidate_run_id = :run
            """), {"project": PROJECT, "run": candidate_run})).scalar_one()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(*(client.post(url, json=body, headers=headers)
                                           for _ in range(6)))
        assert [response.status_code for response in responses] == [202] * 6, \
            [response.text for response in responses]
        assert len({response.json()["job_id"] for response in responses}) == 1
        assert len({response.headers["Location"] for response in responses}) == 1
        assert await count() == 1
        seventh = await client.post(url, json=body, headers=headers)
        assert seventh.status_code == 202, seventh.text
        assert seventh.json()["job_id"] == responses[0].json()["job_id"]
        changed = await client.post(url, json={**body, "judge": "strict"}, headers=headers)
        assert changed.status_code == 409, changed.text
    assert await count() == 1


@pytest.mark.asyncio
async def test_runtime_role_sees_and_changes_only_the_scoped_project(engine):
    other = UUID("0199b167-0000-7000-8000-000000000012")
    async with engine.begin() as connection:
        assert (await connection.execute(text("SELECT count(*) FROM projects"))).scalar_one() == 0
        unscoped = await connection.execute(text("UPDATE projects SET name = name"))
        assert unscoped.rowcount == 0
    async with project_connection(engine, PROJECT) as connection:
        visible = (await connection.execute(text("SELECT id FROM projects"))).scalars().all()
        assert visible == [PROJECT]
        foreign = await connection.execute(text("UPDATE projects SET name = name WHERE id = :other"),
                                           {"other": other})
        assert foreign.rowcount == 0
        scoped = await connection.execute(text("UPDATE projects SET name = name"))
        assert scoped.rowcount == 1


@pytest.mark.asyncio
async def test_ready_reads_migrations_as_the_runtime_role_which_cannot_write_them(engine, monkeypatch):
    monkeypatch.setattr(app.state, "engine", engine, raising=False)
    monkeypatch.setattr(app.state, "cursor_secret", b"0123456789abcdef0123456789abcdef", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health/ready")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}

    from sqlalchemy.exc import ProgrammingError
    with pytest.raises(ProgrammingError, match="permission denied"):
        async with engine.begin() as connection:
            await connection.execute(text("INSERT INTO schema_migrations (version) VALUES ('9999_forged')"))


@pytest.mark.asyncio
async def test_readiness_against_a_healthy_database_answers_within_a_second(engine, monkeypatch):
    import time

    monkeypatch.setattr(app.state, "engine", engine, raising=False)
    monkeypatch.setattr(app.state, "cursor_secret", b"0123456789abcdef0123456789abcdef", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        started = time.monotonic()
        response = await client.get("/health/ready")
        elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}
    assert elapsed < 1
