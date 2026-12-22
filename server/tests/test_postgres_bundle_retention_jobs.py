import contextlib
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.bundles import import_bundle, validate_recording_archive
from anvil_server.capture import create_run, ingest, seal_run
from anvil_server.database import project_connection
from anvil_server.deletion import run_deletion
from anvil_server.events import Event
from anvil_server.exports import process_export, run_export
from anvil_server.jobs import JobQueue, LeaseLost
from anvil_server.retention import sweep_retention
from anvil_server.worker import work_once

from test_postgres_integration import engine, new_uuid7  # noqa: F401

ORGANIZATION = UUID("0199b167-0000-7000-8000-000000000001")


async def fresh_project(engine):
    project_id = new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO projects (id, organization_id, slug, name)
            VALUES (:id, :organization, :slug, 'background jobs')
        """), {"id": project_id, "organization": ORGANIZATION,
               "slug": f"jobs-{secrets.token_hex(6)}"})
    return project_id


async def project_key(engine, project_id, scopes):
    token = issue_key()
    principal, key_id = new_uuid7(), new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'service')
        """), {"id": principal, "organization": ORGANIZATION, "subject": str(principal)})
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash,
              CAST(:scopes AS text[]))
        """), {"id": key_id, "organization": ORGANIZATION, "project": project_id,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token), "scopes": list(scopes)})
    return token


async def sealed_recording(engine, project_id, artifact: bytes | None = None):
    run_id, stream_id = await create_run(engine, project_id)
    await ingest(engine, project_id, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
        sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
        payload={"outcome": "succeeded"}, replay_safe=True)])
    if artifact is not None:
        async with project_connection(engine, project_id) as connection:
            await connection.execute(text("""
                INSERT INTO artifacts(id, project_id, run_id, name, media_type,
                                      sha256_hash, size_bytes, content)
                VALUES (:id, :project, :run, 'notes.txt', 'text/plain', :hash, :size, :content)
            """), {"id": new_uuid7(), "project": project_id, "run": run_id,
                   "hash": hashlib.sha256(artifact).hexdigest(), "size": len(artifact),
                   "content": artifact})
    recording = await seal_run(engine, project_id, run_id)
    return run_id, UUID(recording["recording_id"])


async def queue_export(engine, project_id, recording_id, token, include_artifacts=True):
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/recordings/{recording_id}/exports", params={"project_id": str(project_id)},
            json={"include_artifacts": include_artifacts},
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())})
    assert response.status_code == 202, response.text
    return UUID(response.json()["job_id"])


async def stored_exports(engine, project_id, job_id):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text("""
            SELECT content, sha256_hash FROM archive_exports
            WHERE project_id = :project AND job_id = :job
        """), {"project": project_id, "job": job_id})).mappings().all()


async def expire(engine, project_id, job_id):
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE project_id = :project AND id = :job
        """), {"project": project_id, "job": job_id})


@pytest.mark.asyncio
async def test_worker_turns_a_queued_export_into_a_verified_archive(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    _, recording_id = await sealed_recording(engine, project_id, artifact=b"artifact bytes")
    job_id = await queue_export(engine, project_id, recording_id, token)

    assert await work_once(engine, project_id)

    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    assert (job["status"], job["outcome"], job["error"]) == ("succeeded", "succeeded", None)
    archive_url = f"/v1/projects/{project_id}/exports/{job_id}/archive"
    assert job["result_url"] == archive_url
    [stored] = await stored_exports(engine, project_id, job_id)
    content = bytes(stored["content"])
    assert hashlib.sha256(content).hexdigest() == stored["sha256_hash"]
    recording, _, artifacts = validate_recording_archive(content)
    assert artifacts == {"notes.txt": b"artifact bytes"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        served = await client.get(job["result_url"], headers={"Authorization": f"Bearer {token}"})
    assert served.status_code == 200, served.text
    assert hashlib.sha256(served.content).hexdigest() == stored["sha256_hash"]
    assert not await work_once(engine, project_id)


@pytest.mark.asyncio
async def test_export_without_artifacts_downloads_the_stored_archive(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read"])
    _, recording_id = await sealed_recording(engine, project_id, artifact=b"excluded bytes")
    job_id = await queue_export(engine, project_id, recording_id, token,
                                include_artifacts=False)

    assert await work_once(engine, project_id)

    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    [stored] = await stored_exports(engine, project_id, job_id)
    content = bytes(stored["content"])
    headers = {"Authorization": "Bearer " + token}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        served = await client.get(job["result_url"], headers=headers)

    assert served.status_code == 200, served.text
    assert served.content == content
    assert hashlib.sha256(served.content).hexdigest() == stored["sha256_hash"]
    _, artifacts = import_bundle(served.content)
    assert artifacts == {}
    async with project_connection(engine, project_id) as connection:
        audit_row = (await connection.execute(text("""
            SELECT root_ids, resource_ids, bytes FROM audit_events
            WHERE project_id = :project AND reason = 'archive_download'
            ORDER BY created_at DESC LIMIT 1
        """), {"project": project_id})).mappings().one()
    assert audit_row["root_ids"] == [str(recording_id)]
    assert audit_row["resource_ids"] == [str(job_id)]
    assert audit_row["bytes"] == len(served.content)


@pytest.mark.asyncio
async def test_a_crashed_export_worker_cannot_store_a_second_archive(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read"])
    _, recording_id = await sealed_recording(engine, project_id)
    job_id = await queue_export(engine, project_id, recording_id, token)
    queue = JobQueue(engine, timedelta(seconds=30))
    crashed = new_uuid7()
    assert await queue.acquire_job(project_id, job_id, crashed) is not None
    await expire(engine, project_id, job_id)

    assert await work_once(engine, project_id)
    [first] = await stored_exports(engine, project_id, job_id)
    assert not await run_export(engine, project_id, job_id, crashed)
    with pytest.raises(LeaseLost):
        await queue.complete(project_id, job_id, crashed, "succeeded")

    assert await stored_exports(engine, project_id, job_id) == [first]
    job = await queue.get(project_id, job_id)
    assert (job["status"], job["attempts"]) == ("succeeded", 2)
    assert not await process_export(engine, project_id, job_id)


@pytest.mark.asyncio
async def test_an_export_whose_manifest_does_not_verify_fails_closed(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read"])
    run_id, _ = await create_run(engine, project_id)
    recording_id = new_uuid7()
    manifest = {"project_id": str(project_id), "event_count": 7}
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO recordings(id, run_id, project_id, schema_version, manifest, sha256_hash)
            VALUES (:id, :run, :project, '1', CAST(:manifest AS jsonb), :hash)
        """), {"id": recording_id, "run": run_id, "project": project_id,
               "manifest": encoded.decode(), "hash": hashlib.sha256(encoded).hexdigest()})
    job_id = await queue_export(engine, project_id, recording_id, token)

    assert await work_once(engine, project_id)

    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    assert (job["status"], job["error"], job["result_url"]) == (
        "failed", "export integrity check failed", None)
    [stored] = await stored_exports(engine, project_id, job_id)
    assert stored["content"] is None and stored["sha256_hash"] is None


async def request_deletion(engine, project_id, token, target_kind, target_id):
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/projects/{project_id}/deletions",
            json={"target_kind": target_kind, "target_id": str(target_id)},
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(new_uuid7())})
    assert response.status_code == 202, response.text
    return UUID(response.json()["deletion_id"]), UUID(response.json()["job_id"])


async def surviving(engine, project_id, run_id):
    async with project_connection(engine, project_id) as connection:
        counts = {}
        for table, column in (("runs", "id"), ("events", "run_id"), ("recordings", "run_id"),
                              ("artifacts", "run_id")):
            counts[table] = (await connection.execute(text(
                f"SELECT count(*) FROM {table} WHERE project_id = :project AND {column} = :run"
            ), {"project": project_id, "run": run_id})).scalar_one()
        counts["archive_exports"] = (await connection.execute(text("""
            SELECT count(*) FROM archive_exports JOIN recordings
              ON recordings.id = archive_exports.recording_id
            WHERE archive_exports.project_id = :project AND recordings.run_id = :run
        """), {"project": project_id, "run": run_id})).scalar_one()
    return counts


async def delete_audits(engine, project_id):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text("""
            SELECT id, reason, root_ids, resource_ids, bytes FROM audit_events
            WHERE project_id = :project AND kind = 'delete' ORDER BY id
        """), {"project": project_id})).mappings().all()


@pytest.mark.asyncio
async def test_worker_carries_a_requested_deletion_to_its_terminal_state(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, recording_id = await sealed_recording(engine, project_id, artifact=b"to be deleted")
    kept_run, _ = await sealed_recording(engine, project_id, artifact=b"kept")
    export_job = await queue_export(engine, project_id, recording_id, token)
    assert await work_once(engine, project_id)
    _, job_id = await request_deletion(engine, project_id, token, "run", run_id)
    assert (await surviving(engine, project_id, run_id))["archive_exports"] == 1

    assert await work_once(engine, project_id)

    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    assert (job["status"], job["outcome"]) == ("succeeded", "succeeded")
    assert await surviving(engine, project_id, run_id) == {
        "runs": 0, "events": 0, "recordings": 0, "artifacts": 0, "archive_exports": 0}
    assert (await surviving(engine, project_id, kept_run))["recordings"] == 1
    [evidence] = await delete_audits(engine, project_id)
    assert evidence["reason"] == "user_request"
    assert evidence["root_ids"] == [str(run_id)]
    assert {str(run_id), str(recording_id)} <= set(evidence["resource_ids"])
    assert evidence["bytes"] > 0
    assert await stored_exports(engine, project_id, export_job) == []
    async with project_connection(engine, project_id) as connection:
        with pytest.raises(Exception, match="immutable row cannot be changed"):
            async with connection.begin_nested():
                await connection.execute(text("""
                    DELETE FROM audit_events WHERE project_id = :project AND id = :id
                """), {"project": project_id, "id": evidence["id"]})

    assert not await work_once(engine, project_id)
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE jobs SET status = 'queued', outcome = 'none', finished_at = NULL
            WHERE project_id = :project AND id = :job
        """), {"project": project_id, "job": job_id})
    assert await work_once(engine, project_id)
    assert (await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id))["status"] == "succeeded"
    assert len(await delete_audits(engine, project_id)) == 1


@pytest.mark.asyncio
async def test_recording_deletion_audits_manifest_and_stored_export_bytes(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["admin"])
    reader = await project_key(engine, project_id, ["runs:read"])
    _, recording_id = await sealed_recording(engine, project_id)
    export_job = await queue_export(engine, project_id, recording_id, reader)
    assert await work_once(engine, project_id)

    async with project_connection(engine, project_id) as connection:
        expected = (await connection.execute(text("""
            SELECT octet_length(recordings.manifest::text)
                 + octet_length(archive_exports.content)
            FROM recordings
            JOIN archive_exports
              ON archive_exports.recording_id = recordings.id
             AND archive_exports.project_id = recordings.project_id
            WHERE recordings.project_id = :project
              AND recordings.id = :recording
              AND archive_exports.job_id = :job
        """), {"project": project_id, "recording": recording_id,
               "job": export_job})).scalar_one()

    _, deletion_job = await request_deletion(
        engine, project_id, token, "recording", recording_id)
    assert await work_once(engine, project_id)
    assert (await JobQueue(engine, timedelta(seconds=30)).get(
        project_id, deletion_job))["status"] == "succeeded"
    [evidence] = await delete_audits(engine, project_id)
    assert evidence["bytes"] == expected


@pytest.mark.asyncio
async def test_a_reclaimed_deletion_lease_cannot_delete_or_audit(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    _, job_id = await request_deletion(engine, project_id, token, "run", run_id)
    queue = JobQueue(engine, timedelta(seconds=30))
    crashed = new_uuid7()
    assert await queue.acquire_job(project_id, job_id, crashed) is not None
    await expire(engine, project_id, job_id)

    assert not await run_deletion(engine, project_id, job_id, crashed)
    assert (await surviving(engine, project_id, run_id))["runs"] == 1
    assert await delete_audits(engine, project_id) == []

    assert await work_once(engine, project_id)
    assert (await surviving(engine, project_id, run_id))["runs"] == 0
    assert len(await delete_audits(engine, project_id)) == 1


async def age(engine, project_id, run_id, days, hold=False):
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE runs SET created_at = clock_timestamp() - :days * interval '1 day',
              finished_at = CASE WHEN finished_at IS NULL THEN NULL
                                 ELSE clock_timestamp() - :days * interval '1 day' END,
              retention_hold = :hold
            WHERE project_id = :project AND id = :run
        """), {"project": project_id, "run": run_id, "days": days, "hold": hold})


async def set_retention(engine, project_id, days):
    async with project_connection(engine, project_id) as connection:
        changed = await connection.execute(text("UPDATE projects SET retention_days = :days WHERE id = :id"),
                                           {"days": days, "id": project_id})
        assert changed.rowcount == 1


async def drain(engine, project_id):
    while await work_once(engine, project_id):
        pass


@pytest.mark.asyncio
async def test_retention_deletes_only_expired_sealed_unheld_runs(engine):
    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 7)
    expired, expired_recording = await sealed_recording(engine, project_id)
    recent, _ = await sealed_recording(engine, project_id)
    held, _ = await sealed_recording(engine, project_id)
    unsealed, _ = await create_run(engine, project_id)
    await age(engine, project_id, expired, 8)
    await age(engine, project_id, recent, 6)
    await age(engine, project_id, held, 30, hold=True)
    await age(engine, project_id, unsealed, 30)

    assert await sweep_retention(engine, project_id) == 1
    assert await sweep_retention(engine, project_id) == 0
    await drain(engine, project_id)

    assert (await surviving(engine, project_id, expired))["runs"] == 0
    assert (await surviving(engine, project_id, expired))["recordings"] == 0
    for kept in (recent, held, unsealed):
        assert (await surviving(engine, project_id, kept))["runs"] == 1
    [evidence] = await delete_audits(engine, project_id)
    assert evidence["reason"] == "retention"
    assert evidence["root_ids"] == [str(expired)]
    assert str(expired_recording) in evidence["resource_ids"]

    await drain(engine, project_id)
    assert await sweep_retention(engine, project_id) == 0
    assert len(await delete_audits(engine, project_id)) == 1


@pytest.mark.asyncio
async def test_one_sweep_queues_every_expired_run_beyond_its_batch_size(engine):
    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 1)
    runs = [(await sealed_recording(engine, project_id))[0] for _ in range(5)]
    for run_id in runs:
        await age(engine, project_id, run_id, 3)

    assert await sweep_retention(engine, project_id, limit=2) == 5
    assert await sweep_retention(engine, project_id, limit=2) == 0
    for run_id in runs:
        assert await retention_job(engine, project_id, run_id) is not None


@pytest.mark.asyncio
async def test_retention_honors_a_hold_set_after_deletion_is_queued(engine):
    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 1)
    run_id, _ = await sealed_recording(engine, project_id)
    await age(engine, project_id, run_id, 3)

    assert await sweep_retention(engine, project_id) == 1
    async with project_connection(engine, project_id) as connection:
        job_id = (await connection.execute(text("""
            SELECT job_id FROM deletion_requests
            WHERE project_id = :project AND target_id = :run
        """), {"project": project_id, "run": run_id})).scalar_one()
    await age(engine, project_id, run_id, 3, hold=True)

    assert await work_once(engine, project_id)
    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    assert (job["status"], job["outcome"]) == ("succeeded", "succeeded")
    assert (await surviving(engine, project_id, run_id))["runs"] == 1
    assert (await surviving(engine, project_id, run_id))["recordings"] == 1
    assert await delete_audits(engine, project_id) == []
    assert await sweep_retention(engine, project_id) == 0


@pytest.mark.asyncio
async def test_one_projects_retention_does_not_touch_another(engine):
    short = await fresh_project(engine)
    long = await fresh_project(engine)
    await set_retention(engine, short, 1)
    await set_retention(engine, long, 30)
    short_run, _ = await sealed_recording(engine, short)
    long_run, _ = await sealed_recording(engine, long)
    await age(engine, short, short_run, 5)
    await age(engine, long, long_run, 5)

    await drain(engine, short)
    await drain(engine, long)

    assert (await surviving(engine, short, short_run))["runs"] == 0
    assert (await surviving(engine, long, long_run))["runs"] == 1
    assert await delete_audits(engine, long) == []


async def assert_cancelled_and_released(engine, project_id, job_id):
    job = await JobQueue(engine, timedelta(seconds=30)).get(project_id, job_id)
    assert (job["status"], job["outcome"]) == ("cancelled", "cancelled")
    assert job["lease_token"] is None and job["lease_expires_at"] is None
    assert job["result_url"] is None


async def cancel_from_another_transaction(engine, project_id, job_id):
    assert (await JobQueue(engine, timedelta(seconds=30)).cancel(
        project_id, job_id))["status"] == "cancelling"


@pytest.mark.asyncio
async def test_an_export_cancelled_mid_build_stores_no_archive(engine, monkeypatch):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read"])
    _, recording_id = await sealed_recording(engine, project_id, artifact=b"cancelled export")
    job_id = await queue_export(engine, project_id, recording_id, token)
    import anvil_server.exports as exports
    build = exports._archive

    async def build_then_cancel(*args):
        archive = await build(*args)
        await cancel_from_another_transaction(engine, project_id, job_id)
        return archive

    monkeypatch.setattr(exports, "_archive", build_then_cancel)

    assert await work_once(engine, project_id)

    await assert_cancelled_and_released(engine, project_id, job_id)
    [stored] = await stored_exports(engine, project_id, job_id)
    assert stored["content"] is None and stored["sha256_hash"] is None
    assert not await work_once(engine, project_id)


@pytest.mark.asyncio
async def test_a_deletion_cancelled_mid_transaction_leaves_the_graph_whole(engine, monkeypatch):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["admin"])
    run_id, _ = await sealed_recording(engine, project_id, artifact=b"cancelled deletion")
    before = await surviving(engine, project_id, run_id)
    _, job_id = await request_deletion(engine, project_id, token, "run", run_id)
    import anvil_server.deletion as deletion
    destroy = deletion._destroy

    async def destroy_then_cancel(*args):
        await destroy(*args)
        await cancel_from_another_transaction(engine, project_id, job_id)

    monkeypatch.setattr(deletion, "_destroy", destroy_then_cancel)

    assert await work_once(engine, project_id)

    await assert_cancelled_and_released(engine, project_id, job_id)
    assert await surviving(engine, project_id, run_id) == before
    assert await delete_audits(engine, project_id) == []
    assert not await work_once(engine, project_id)


@pytest.mark.asyncio
async def test_a_cancelled_retention_deletion_is_not_requeued(engine):
    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 1)
    run_id, _ = await sealed_recording(engine, project_id)
    await age(engine, project_id, run_id, 3)
    assert await sweep_retention(engine, project_id) == 1
    async with project_connection(engine, project_id) as connection:
        job_id = (await connection.execute(text("""
            SELECT job_id FROM deletion_requests WHERE project_id = :project AND target_id = :run
        """), {"project": project_id, "run": run_id})).scalar_one()
    queue = JobQueue(engine, timedelta(seconds=30))
    lease = new_uuid7()
    assert await queue.acquire_job(project_id, job_id, lease) is not None
    await cancel_from_another_transaction(engine, project_id, job_id)

    assert not await run_deletion(engine, project_id, job_id, lease)

    await assert_cancelled_and_released(engine, project_id, job_id)
    await drain(engine, project_id)
    assert (await surviving(engine, project_id, run_id))["runs"] == 1
    assert await delete_audits(engine, project_id) == []


@pytest.mark.asyncio
async def test_worker_resolves_a_comparison_created_through_the_api(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "replay:write"])
    _, baseline_id = await sealed_recording(engine, project_id)
    candidate_id, _ = await sealed_recording(engine, project_id)
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            f"/v1/projects/{project_id}/comparisons",
            json={"baseline_recording_id": str(baseline_id),
                  "candidate_run_id": str(candidate_id)},
            headers={**headers, "Idempotency-Key": str(new_uuid7())})
        assert created.status_code == 202, created.text
        comparison_url = created.headers["location"]
        assert (await client.get(f"{comparison_url}/report", headers=headers)).status_code == 404

        assert await work_once(engine, project_id)
        assert not await work_once(engine, project_id)

        summary = await client.get(comparison_url, headers=headers)
        report = await client.get(f"{comparison_url}/report", headers=headers)
    assert summary.status_code == 200, summary.text
    assert (summary.json()["status"], summary.json()["infrastructure"]) == ("succeeded", "ok")
    assert report.status_code == 200, report.text
    assert report.json()["report_version"] == "1"


CURSOR_SECRET = b"0123456789abcdef0123456789abcdef"


async def api(engine, token, method, path, body=None, key=None):
    """Call the API as `token`, with the app state every route here needs."""
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, json=body, headers=headers)


async def post_deletion(engine, project_id, token, target_kind, target_id, key=None):
    response = await api(engine, token, "POST", f"/v1/projects/{project_id}/deletions",
                         {"target_kind": target_kind, "target_id": str(target_id)},
                         key or str(new_uuid7()))
    if response.status_code == 202:
        job = await api(engine, token, "GET", response.json()["job_url"])
        assert job.status_code == 200, job.text
        assert response.json()["status"] == job.json()["status"]
    return response


async def deletion_jobs(engine, project_id):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text("""
            SELECT count(*) FROM jobs WHERE project_id = :project AND kind = 'deletion'
        """), {"project": project_id})).scalar_one()


async def retention_job(engine, project_id, run_id):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text("""
            SELECT job_id FROM deletion_requests WHERE project_id = :project AND target_id = :run
        """), {"project": project_id, "run": run_id})).scalar_one()


async def events_status(engine, project_id, token, run_id):
    return (await api(engine, token, "GET",
                      f"/v1/projects/{project_id}/runs/{run_id}/events")).status_code


async def audit_event_id(engine, project_id, token, deletion_id):
    response = await api(engine, token, "GET", f"/v1/projects/{project_id}/deletions/{deletion_id}")
    assert response.status_code == 200, response.text
    return response.json()["audit_event_id"]


@pytest.mark.asyncio
async def test_a_cancelled_deletion_can_be_requested_again(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    first = await post_deletion(engine, project_id, token, "run", run_id)
    assert first.status_code == 202, first.text
    cancelled = await api(engine, token, "POST",
                          f"/v1/projects/{project_id}/jobs/{first.json()['job_id']}:cancel")
    assert cancelled.json()["status"] == "cancelled", cancelled.text

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert again.json()["job_id"] != first.json()["job_id"]
    assert again.json()["status"] == "queued"
    assert await work_once(engine, project_id)
    job = await api(engine, token, "GET", again.json()["job_url"])
    assert job.json()["status"] == "succeeded"
    assert await audit_event_id(engine, project_id, token, again.json()["deletion_id"]) is not None
    assert await events_status(engine, project_id, token, run_id) == 404


@pytest.mark.asyncio
async def test_a_failed_deletion_can_be_requested_again(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    first = await post_deletion(engine, project_id, token, "run", run_id)
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            UPDATE jobs SET status = 'failed', outcome = 'failed', attempts = max_attempts,
              error = 'deletion failed: OperationalError', finished_at = clock_timestamp()
            WHERE project_id = :project AND id = :job
        """), {"project": project_id, "job": UUID(first.json()["job_id"])})

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert again.json()["job_id"] != first.json()["job_id"]
    assert await work_once(engine, project_id)
    job = await api(engine, token, "GET", again.json()["job_url"])
    assert job.json()["status"] == "succeeded"
    assert await events_status(engine, project_id, token, run_id) == 404


async def held_and_skipped(engine, project_id):
    await set_retention(engine, project_id, 1)
    run_id, _ = await sealed_recording(engine, project_id)
    await age(engine, project_id, run_id, 3)
    assert await sweep_retention(engine, project_id) == 1
    job_id = await retention_job(engine, project_id, run_id)
    await age(engine, project_id, run_id, 3, hold=True)
    assert await work_once(engine, project_id)
    assert (await JobQueue(engine, timedelta(seconds=30)).get(
        project_id, job_id))["status"] == "succeeded"
    assert (await surviving(engine, project_id, run_id))["runs"] == 1
    return run_id, job_id


@pytest.mark.asyncio
async def test_a_hold_skipped_retention_deletion_can_be_requested_after_the_hold_clears(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, skipped = await held_and_skipped(engine, project_id)
    await age(engine, project_id, run_id, 3, hold=False)

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert UUID(again.json()["job_id"]) != skipped
    assert await work_once(engine, project_id)
    assert await events_status(engine, project_id, token, run_id) == 404
    assert await audit_event_id(engine, project_id, token, again.json()["deletion_id"]) is not None


@pytest.mark.asyncio
async def test_a_user_deletion_of_a_held_run_goes_ahead_after_a_skipped_retention(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await held_and_skipped(engine, project_id)

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert await work_once(engine, project_id)
    assert await events_status(engine, project_id, token, run_id) == 404
    [evidence] = await delete_audits(engine, project_id)
    assert evidence["reason"] == "user_request"


@pytest.mark.asyncio
async def test_a_queued_deletion_is_reused_for_a_new_request(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    first = await post_deletion(engine, project_id, token, "run", run_id)

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert (again.json()["job_id"], again.json()["deletion_id"], again.json()["status"]) == (
        first.json()["job_id"], first.json()["deletion_id"], "queued")
    assert await deletion_jobs(engine, project_id) == 1


@pytest.mark.asyncio
async def test_a_running_deletion_reports_running_to_a_new_request(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    first = await post_deletion(engine, project_id, token, "run", run_id)
    assert await JobQueue(engine, timedelta(seconds=30)).acquire_job(
        project_id, UUID(first.json()["job_id"]), new_uuid7()) is not None

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert (again.json()["job_id"], again.json()["status"]) == (first.json()["job_id"], "running")
    assert await deletion_jobs(engine, project_id) == 1


@pytest.mark.asyncio
async def test_a_completed_deletion_cannot_be_requested_again(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    first = await post_deletion(engine, project_id, token, "run", run_id)
    assert await work_once(engine, project_id)
    assert await audit_event_id(engine, project_id, token, first.json()["deletion_id"]) is not None

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 404, again.text
    assert again.json()["code"] == "not_found"


@pytest.mark.asyncio
async def test_a_replayed_deletion_returns_the_stored_response(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    run_id, _ = await sealed_recording(engine, project_id)
    key = str(new_uuid7())
    first = await post_deletion(engine, project_id, token, "run", run_id, key)
    await api(engine, token, "POST",
              f"/v1/projects/{project_id}/jobs/{first.json()['job_id']}:cancel")

    replay = await api(engine, token, "POST", f"/v1/projects/{project_id}/deletions",
                       {"target_kind": "run", "target_id": str(run_id)}, key)

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()
    assert await deletion_jobs(engine, project_id) == 1


@pytest.mark.asyncio
async def test_a_re_requested_retention_deletion_is_not_swept_again(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    await set_retention(engine, project_id, 1)
    run_id, _ = await sealed_recording(engine, project_id)
    await age(engine, project_id, run_id, 3)
    assert await sweep_retention(engine, project_id) == 1
    retention = await retention_job(engine, project_id, run_id)
    await api(engine, token, "POST", f"/v1/projects/{project_id}/jobs/{retention}:cancel")

    again = await post_deletion(engine, project_id, token, "run", run_id)

    assert again.status_code == 202, again.text
    assert UUID(again.json()["job_id"]) != retention
    assert await sweep_retention(engine, project_id) == 0
    assert await deletion_jobs(engine, project_id) == 2
    async with project_connection(engine, project_id) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM deletion_requests WHERE project_id = :project
        """), {"project": project_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_serving_worker_queues_retention_for_an_expired_run(engine):
    import asyncio

    from anvil_server.worker import serve

    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 7)
    run_id, _ = await sealed_recording(engine, project_id)
    await age(engine, project_id, run_id, 8)

    async def retention_reason():
        async with project_connection(engine, project_id) as connection:
            return (await connection.execute(text("""
                SELECT reason FROM deletion_requests WHERE project_id = :project AND target_id = :run
            """), {"project": project_id, "run": run_id})).scalar_one_or_none()

    worker = asyncio.create_task(serve(engine, project_id, interval=0.05))
    try:
        deadline = asyncio.get_running_loop().time() + 30
        while await retention_reason() is None:
            assert asyncio.get_running_loop().time() < deadline, "no retention deletion queued"
            await asyncio.sleep(0.05)
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
    assert await retention_reason() == "retention"


@pytest.mark.asyncio
async def test_the_retention_sweep_is_served_by_an_index(engine):
    from anvil_server.retention import EXPIRED_RUNS_SQL

    project_id = await fresh_project(engine)
    async with project_connection(engine, project_id) as connection:
        # With sequential scans priced out, the plan avoids one only if an index serves the query.
        await connection.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await connection.execute(
            text("EXPLAIN " + EXPIRED_RUNS_SQL), {"project": project_id, "limit": 100})).scalars())
    assert "Seq Scan on runs" not in plan, plan
    assert " on runs_retention_" in plan or " using runs_retention_" in plan, plan


@pytest.mark.asyncio
async def test_an_imported_run_keeps_its_agent_adapter_and_times(engine):
    import base64

    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin", "replay:write"])
    trace = "0af7651916cd43dd8448eb211c80319c"
    run_id, stream_id = await create_run(engine, project_id, agent_name="a", adapter="x",
                                         adapter_version="1", trace_id=trace)
    started = datetime(2026, 12, 1, 9, 30, 0, 125000, tzinfo=timezone.utc)
    completed = started + timedelta(seconds=42)
    await ingest(engine, project_id, run_id, stream_id, [
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
              sequence=0, type="run.started", occurred_at=started, trace_id=trace,
              payload={"agent_name": "a", "adapter": "x", "adapter_version": "1",
                       "redactions": [], "replay_safe": True}, replay_safe=True),
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
              sequence=1, type="run.completed", occurred_at=completed, trace_id=trace,
              payload={"outcome": "succeeded"}, replay_safe=True)])
    recording = await seal_run(engine, project_id, run_id)
    job_id = await queue_export(engine, project_id, UUID(recording["recording_id"]), token)
    assert await work_once(engine, project_id)
    [stored] = await stored_exports(engine, project_id, job_id)
    archive = bytes(stored["content"])
    await request_deletion(engine, project_id, token, "run", run_id)
    assert await work_once(engine, project_id)
    assert (await surviving(engine, project_id, run_id))["runs"] == 0

    imported = await api(engine, token, "POST", f"/v1/projects/{project_id}/imports:verified",
                         {"archive_base64": base64.b64encode(archive).decode()})
    assert imported.status_code == 201, imported.text

    run = await api(engine, token, "GET", f"/v1/runs/{run_id}?project_id={project_id}")
    assert run.status_code == 200, run.text
    body = run.json()
    assert (body["agent_name"], body["adapter"], body["adapter_version"], body["trace_id"]) == (
        "a", "x", "1", trace)
    assert datetime.fromisoformat(body["started_at"]) == started
    assert datetime.fromisoformat(body["ended_at"]) == completed
    listed = await api(engine, token, "GET", f"/v1/runs?project_id={project_id}")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [str(run_id)]
    for item in listed.json()["items"]:
        assert all(isinstance(item[field], str) for field in ("agent_name", "adapter", "adapter_version"))


async def open_run_with_terminal(engine, project_id):
    run_id, stream_id = await create_run(engine, project_id)
    await ingest(engine, project_id, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
        sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
        payload={"outcome": "succeeded"}, replay_safe=True)])
    return run_id


async def upload(engine, token, project_id, run_id, name, contents: bytes):
    return await api(engine, token, "POST", f"/v1/projects/{project_id}/runs/{run_id}/artifacts",
                     {"name": name, "content_type": "text/plain",
                      "content_base64": __import__("base64").b64encode(contents).decode()})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["a/b.png", "a\\b.png", "screenshots/step-1.png", ".", ".."])
async def test_an_artifact_name_that_cannot_be_exported_is_refused_at_upload(engine, name):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["capture:write"])
    run_id = await open_run_with_terminal(engine, project_id)
    response = await upload(engine, token, project_id, run_id, name, b"pixels")
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_request"
    async with project_connection(engine, project_id) as connection:
        assert (await connection.execute(text(
            "SELECT count(*) FROM artifacts WHERE project_id = :project"),
            {"project": project_id})).scalar_one() == 0


@pytest.mark.asyncio
async def test_a_second_artifact_with_the_same_name_and_other_bytes_is_a_conflict(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["capture:write"])
    run_id = await open_run_with_terminal(engine, project_id)
    first = await upload(engine, token, project_id, run_id, "log.txt", b"first log")
    assert first.status_code == 201, first.text
    clash = await upload(engine, token, project_id, run_id, "log.txt", b"second log")
    assert clash.status_code == 409, clash.text
    assert clash.json()["code"] == "conflict"
    again = await upload(engine, token, project_id, run_id, "log.txt", b"first log")
    assert again.status_code == 201, again.text
    assert again.json()["id"] == first.json()["id"]
    other_run = await open_run_with_terminal(engine, project_id)
    elsewhere = await upload(engine, token, project_id, other_run, "log.txt", b"second log")
    assert elsewhere.status_code == 201, elsewhere.text


@pytest.mark.asyncio
async def test_a_recording_with_two_artifacts_downloads_and_reimports(engine):
    import base64
    import io
    import zipfile
    project_id = await fresh_project(engine)
    capture = await project_key(engine, project_id, ["capture:write"])
    reader = await project_key(engine, project_id, ["runs:read"])
    run_id = await open_run_with_terminal(engine, project_id)
    for name, contents in (("a.txt", b"alpha"), ("b.txt", b"bravo")):
        response = await upload(engine, capture, project_id, run_id, name, contents)
        assert response.status_code == 201, response.text
    recording = await seal_run(engine, project_id, run_id)
    archive = await api(engine, reader, "GET",
                        f"/v1/projects/{project_id}/recordings/{recording['recording_id']}/archive")
    assert archive.status_code == 200, archive.text
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        members = [name for name in bundle.namelist() if name.startswith("artifacts/")]
    assert len(members) == 2
    # An archive imports only into its own project, so empty that project first.
    admin = await project_key(engine, project_id, ["admin"])
    await request_deletion(engine, project_id, admin, "run", run_id)
    assert await work_once(engine, project_id)
    assert await surviving(engine, project_id, run_id) == {
        "runs": 0, "events": 0, "recordings": 0, "artifacts": 0, "archive_exports": 0}
    importer = await project_key(engine, project_id, ["replay:write"])
    imported = await api(engine, importer, "POST", f"/v1/projects/{project_id}/imports:verified",
                         {"archive_base64": base64.b64encode(archive.content).decode()})
    assert imported.status_code == 201, imported.text
    async with project_connection(engine, project_id) as connection:
        assert sorted((await connection.execute(text(
            "SELECT name FROM artifacts WHERE project_id = :project"),
            {"project": project_id})).scalars().all()) == ["a.txt", "b.txt"]


async def compare_many(engine, project_id, count, recording_id, run_id):
    """Plant `count` comparisons of `run_id` against `recording_id`."""
    rows = [{"id": new_uuid7(), "project": project_id, "recording": recording_id,
             "run": run_id, "job": new_uuid7()} for _ in range(count)]
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO comparisons(id, project_id, baseline_recording_id, candidate_run_id, job_id)
            VALUES (:id, :project, :recording, :run, :job)
        """), rows)
    return [str(row["id"]) for row in rows]


@pytest.mark.asyncio
async def test_a_recording_compared_a_thousand_times_is_deleted_and_audited(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["runs:read", "admin"])
    _, recording_id = await sealed_recording(engine, project_id)
    candidate, _ = await sealed_recording(engine, project_id)
    comparisons = await compare_many(engine, project_id, 1000, recording_id, candidate)

    response = await post_deletion(engine, project_id, token, "recording", recording_id)
    assert response.status_code == 202, response.text
    assert await work_once(engine, project_id)

    job = await api(engine, token, "GET", response.json()["job_url"])
    assert job.json()["status"] == "succeeded"
    assert await audit_event_id(engine, project_id, token,
                                response.json()["deletion_id"]) is not None
    assert (await api(engine, token, "GET",
                      f"/v1/projects/{project_id}/recordings/{recording_id}")).status_code == 404
    rows = await delete_audits(engine, project_id)
    assert all(len(row["root_ids"]) <= 1000 and len(row["resource_ids"]) <= 1000
               for row in rows)
    assert {str(recording_id), *comparisons} <= {
        resource for row in rows for resource in row["resource_ids"]}


@pytest.mark.asyncio
async def test_retention_deletes_a_run_that_is_the_candidate_of_a_thousand_comparisons(engine):
    project_id = await fresh_project(engine)
    await set_retention(engine, project_id, 30)
    _, baseline = await sealed_recording(engine, project_id)
    expired, _ = await sealed_recording(engine, project_id)
    await compare_many(engine, project_id, 1000, baseline, expired)
    await age(engine, project_id, expired, 31)

    assert await sweep_retention(engine, project_id) == 1
    assert await work_once(engine, project_id)

    job = await JobQueue(engine, timedelta(seconds=30)).get(
        project_id, await retention_job(engine, project_id, expired))
    assert job["status"] == "succeeded"
    assert (await surviving(engine, project_id, expired))["runs"] == 0
    assert any(row["reason"] == "retention" and str(expired) in row["root_ids"]
               for row in await delete_audits(engine, project_id))


@pytest.mark.asyncio
async def test_a_small_deletion_writes_exactly_one_audit_row(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["admin"])
    _, recording_id = await sealed_recording(engine, project_id)
    candidate, _ = await sealed_recording(engine, project_id)
    comparisons = await compare_many(engine, project_id, 3, recording_id, candidate)

    await request_deletion(engine, project_id, token, "recording", recording_id)
    assert await work_once(engine, project_id)

    [evidence] = await delete_audits(engine, project_id)
    assert set(evidence["resource_ids"]) == {str(recording_id), *comparisons}


@pytest.mark.asyncio
async def test_a_recording_compared_past_the_bind_parameter_limit_is_deleted(engine):
    project_id = await fresh_project(engine)
    token = await project_key(engine, project_id, ["admin"])
    _, recording_id = await sealed_recording(engine, project_id)
    candidate, _ = await sealed_recording(engine, project_id)
    comparisons = [new_uuid7() for _ in range(33_000)]
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("""
            INSERT INTO comparisons(id, project_id, baseline_recording_id, candidate_run_id, job_id)
            SELECT id, :project, :recording, :run, gen_random_uuid()
            FROM unnest(CAST(:ids AS uuid[])) AS id
        """), {"project": project_id, "recording": recording_id, "run": candidate,
               "ids": comparisons})

    response = await post_deletion(engine, project_id, token, "recording", recording_id)
    assert response.status_code == 202, response.text
    assert await work_once(engine, project_id)

    job = await api(engine, token, "GET", response.json()["job_url"])
    assert job.json()["status"] == "succeeded", job.json()
    async with project_connection(engine, project_id) as connection:
        assert (await connection.execute(text(
            "SELECT count(*) FROM comparisons WHERE project_id = :project"),
            {"project": project_id})).scalar_one() == 0
    destroyed = [resource for row in await delete_audits(engine, project_id)
                 for resource in row["resource_ids"]]
    assert sorted(destroyed) == sorted([str(recording_id), *map(str, comparisons)])
