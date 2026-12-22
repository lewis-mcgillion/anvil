"""HTTP contract for administration, import and idempotent mutations on PostgreSQL."""

import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import UUID

import pytest
import yaml
from pathlib import Path
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.bundles import export_bundle
from anvil_server.database import project_connection
from anvil_server.deletion import process_deletion
from anvil_server.events import Event
from anvil_server.sealing import seal

from openapi_schema import published_validator
from test_bundles import deeply_nested_archive
from test_postgres_integration import PROJECT, _sealed_baseline, engine, new_uuid7  # noqa: F401

ORGANIZATION = "0199b167-0000-7000-8000-000000000001"
OTHER_PROJECT = UUID("0199b167-0000-7000-8000-000000000012")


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
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash, :scopes)
        """), {"id": key_id, "organization": ORGANIZATION, "project": project_id,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token), "scopes": scopes})
    return {"Authorization": f"Bearer {token}"}


def published_properties(name):
    contract = yaml.safe_load((Path(__file__).parents[2] / "api/openapi.yaml").read_text())
    schema = contract["components"]["schemas"][name]
    assert schema.get("additionalProperties") is False, name
    return set(schema["properties"])


def accepted_schema(operation_id):
    contract = yaml.safe_load((Path(__file__).parents[2] / "api/openapi.yaml").read_text())
    operation = next(operation for path in contract["paths"].values()
                     for operation in path.values() if operation.get("operationId") == operation_id)
    name = operation["responses"]["202"]["$ref"].rsplit("/", 1)[1]
    response = contract["components"]["responses"][name]
    return response, response["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[1]


UUID7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def importable_archive(project_id):
    run_id, stream_id, event_id = new_uuid7(), new_uuid7(), new_uuid7()
    event = Event(schema_version="1", event_id=event_id, run_id=run_id, stream_id=stream_id,
                  sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
                  payload={"safe": True}, replay_safe=True)
    summary = [{"event_id": str(event_id), "stream_id": str(stream_id), "sequence": 0,
                "type": "run.completed", "parent_event_ids": [], "invocation_id": None,
                "replay_safe": True}]
    manifest = seal(str(run_id), str(project_id), summary,
                    [{"stream_id": str(stream_id), "terminal": True}], [])
    manifest["artifacts"] = []
    recording = {"schema_version": "1", "run_id": str(run_id), "manifest": manifest,
                 "events": [event.model_dump(mode="json")]}
    recording["manifest_sha256"] = hashlib.sha256(json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    recording["events_sha256"] = hashlib.sha256(json.dumps(
        recording["events"], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()
    archive = export_bundle(str(new_uuid7()), {}, recording)
    return run_id, {"archive_base64": base64.b64encode(archive).decode()}


async def count(engine, project_id, sql, **params):
    async with project_connection(engine, project_id) as connection:
        return (await connection.execute(text(sql), {"project": project_id, **params})).scalar_one()


@pytest.mark.asyncio
async def test_verified_import_honors_an_optional_idempotency_key(engine):
    app.state.engine = engine
    headers = await project_key(engine, PROJECT, ["replay:write"])
    url = f"/v1/projects/{PROJECT}/imports:verified"
    run_id, body = importable_archive(PROJECT)
    other_run, other_body = importable_archive(PROJECT)
    keyed = {**headers, "Idempotency-Key": str(new_uuid7())}
    async with client() as http:
        assert (await http.post(url, json=body, headers={
            **headers, "Idempotency-Key": "short"})).status_code == 400
        created = await http.post(url, json=body, headers=keyed)
        assert created.status_code == 201, created.text
        assert created.json()["run_id"] == str(run_id)
        assert set(created.json()) == published_properties("ImportResult")
        replayed = await http.post(url, json=body, headers=keyed)
        assert replayed.status_code == 201, replayed.text
        assert replayed.json() == created.json()
        conflict = await http.post(url, json=other_body, headers=keyed)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
        unkeyed_retry = await http.post(url, json=body, headers=headers)
        assert unkeyed_retry.status_code == 409
        assert unkeyed_retry.json()["code"] == "conflict"
    assert await count(engine, PROJECT, """
        SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run
    """, run=run_id) == 1
    assert await count(engine, PROJECT, """
        SELECT count(*) FROM runs WHERE project_id = :project AND id = :run
    """, run=other_run) == 0


@pytest.mark.asyncio
async def test_verified_import_rejects_json_nested_too_deeply_to_parse(engine):
    app.state.engine = engine
    headers = await project_key(engine, PROJECT, ["replay:write"])
    url = f"/v1/projects/{PROJECT}/imports:verified"
    runs = "SELECT count(*) FROM runs WHERE project_id = :project"
    before = await count(engine, PROJECT, runs)
    async with client() as http:
        for member in ("manifest.json", "recording.json"):
            body = {"archive_base64": base64.b64encode(deeply_nested_archive(member)).decode()}
            response = await http.post(url, json=body, headers=headers)
            assert response.status_code == 400, response.text
            assert response.headers["content-type"].startswith("application/problem+json")
            assert response.json()["code"] == "invalid_request"
    assert await count(engine, PROJECT, runs) == before


@pytest.mark.asyncio
async def test_cancel_is_repeatable_and_rejects_finished_jobs(engine):
    from datetime import timedelta
    from anvil_server.jobs import JobQueue
    app.state.engine = engine
    admin = await project_key(engine, PROJECT, ["admin"])
    replay = await project_key(engine, PROJECT, ["replay:write"])
    queue = JobQueue(engine, timedelta(seconds=30))
    queued, running, finished = new_uuid7(), new_uuid7(), new_uuid7()
    for job in (queued, running, finished):
        await queue.create(PROJECT, job, "export")
    await queue.acquire_job(PROJECT, running, new_uuid7())
    token = new_uuid7()
    await queue.acquire_job(PROJECT, finished, token)
    await queue.complete(PROJECT, finished, token, "succeeded")
    async with client() as http:
        def cancel(job, headers=admin):
            return http.post(f"/v1/projects/{PROJECT}/jobs/{job}:cancel", headers=headers)
        assert (await cancel(queued, replay)).status_code == 403
        for job, state in ((queued, "cancelled"), (running, "cancelling")):
            first = await cancel(job)
            assert first.status_code == 200, first.text
            assert first.json()["status"] == state
            assert set(first.json()) == published_properties("JobCancellation")
            assert (first.json()["id"], first.json()["kind"], first.json()["attempts"]) == (
                str(job), "export", 1 if job == running else 0)
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00", first.json()["created_at"])
            repeated = await cancel(job)
            assert repeated.status_code == 200, repeated.text
            assert repeated.json() == first.json()
        rejected = await cancel(finished)
        assert rejected.status_code == 409
        assert rejected.json()["code"] == "conflict"
        assert (await cancel(new_uuid7())).status_code == 404
    assert (await queue.get(PROJECT, finished))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_job_status_is_limited_to_the_scope_that_created_it(engine):
    from datetime import timedelta
    from anvil_server.jobs import JobQueue

    app.state.engine = engine
    capture = await project_key(engine, PROJECT, ["capture:write"])
    reader = await project_key(engine, PROJECT, ["runs:read"])
    queue = JobQueue(engine, timedelta(seconds=30))
    seal_job, export_job, deletion_job = (new_uuid7() for _ in range(3))
    await queue.create(PROJECT, seal_job, "seal")
    await queue.create(PROJECT, export_job, "export")
    await queue.create(PROJECT, deletion_job, "deletion")

    try:
        async with client() as http:
            seal = await http.get(f"/v1/projects/{PROJECT}/jobs/{seal_job}", headers=capture)
            assert seal.status_code == 200, seal.text
            assert seal.json()["kind"] == "seal"
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{export_job}",
                                   headers=capture)).status_code == 403
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{deletion_job}",
                                   headers=capture)).status_code == 403
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{seal_job}",
                                   headers=reader)).status_code == 403
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{new_uuid7()}",
                                   headers=capture)).status_code == 404
    finally:
        # Leave no queued jobs behind for tests that claim the next job by kind.
        for job in (seal_job, export_job, deletion_job):
            await queue.cancel(PROJECT, job)


@pytest.mark.asyncio
async def test_project_settings_validate_and_require_admin(engine):
    app.state.engine = engine
    admin = await project_key(engine, PROJECT, ["admin"])
    reader = await project_key(engine, PROJECT, ["runs:read"])
    url = f"/v1/projects/{PROJECT}"
    async with client() as http:
        for body in ({}, {"name": None}, {"retention_days": 0}, {"unknown": 1}):
            response = await http.patch(url, json=body, headers=admin)
            assert response.status_code == 400, body
            assert response.json()["code"] == "invalid_request"
        denied = await http.patch(url, json={"retention_days": 7}, headers=reader)
        assert denied.status_code == 403
        assert denied.json()["code"] == "forbidden"
        foreign = await http.patch(f"/v1/projects/{OTHER_PROJECT}", json={"retention_days": 7},
                                   headers=admin)
        assert foreign.status_code == 401
        assert foreign.json()["code"] == "unauthenticated"
        updated = await http.patch(url, json={"retention_days": 45}, headers=admin)
        assert updated.status_code == 200, updated.text
        assert updated.json()["retention_days"] == 45
        await http.patch(url, json={"retention_days": 30}, headers=admin)
    assert await count(engine, OTHER_PROJECT, """
        SELECT count(*) FROM projects WHERE id = :project AND retention_days = 7
    """) == 0


@pytest.mark.asyncio
async def test_create_run_replays_a_key_and_rejects_a_changed_body(engine):
    app.state.engine = engine
    headers = {**await project_key(engine, PROJECT, ["capture:write"]),
               "Idempotency-Key": str(new_uuid7())}
    url = f"/v1/projects/{PROJECT}/runs"
    body = {"agent_name": "agent", "adapter": "adk", "adapter_version": "1"}
    async with client() as http:
        created = await http.post(url, json=body, headers=headers)
        assert created.status_code == 201, created.text
        replayed = await http.post(url, json=body, headers=headers)
        assert replayed.status_code == 201, replayed.text
        assert replayed.json()["id"] == created.json()["id"]
        conflict = await http.post(url, json={**body, "agent_name": "other"}, headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
    assert await count(engine, PROJECT, """
        SELECT count(*) FROM runs WHERE project_id = :project AND agent_name = 'other'
    """) == 0


@pytest.mark.asyncio
async def test_create_api_key_replays_a_key_and_rejects_a_changed_body(engine):
    app.state.engine = engine
    headers = {**await project_key(engine, PROJECT, ["admin"]),
               "Idempotency-Key": str(new_uuid7())}
    url = f"/v1/projects/{PROJECT}/keys"
    name = str(new_uuid7())
    async with client() as http:
        created = await http.post(url, json={"name": name, "scopes": ["runs:read"]}, headers=headers)
        assert created.status_code == 201, created.text
        replayed = await http.post(url, json={"name": name, "scopes": ["runs:read"]}, headers=headers)
        assert replayed.status_code == 201, replayed.text
        assert replayed.json()["id"] == created.json()["id"]
        conflict = await http.post(url, json={"name": name, "scopes": ["metrics:read"]},
                                   headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
    assert await count(engine, PROJECT, """
        SELECT count(*) FROM api_keys WHERE project_id = :project AND name = :name
    """, name=name) == 1


@pytest.mark.asyncio
async def test_create_comparison_replays_a_key_and_rejects_a_changed_body(engine):
    from anvil_server.capture import create_run, ingest, seal_run
    app.state.engine = engine
    headers = {**await project_key(engine, PROJECT, ["replay:write"]),
               "Idempotency-Key": str(new_uuid7())}
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
        sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
        payload={}, replay_safe=True)])
    recording = (await seal_run(engine, PROJECT, run_id))["recording_id"]
    candidate, _ = await create_run(engine, PROJECT)
    url = f"/v1/projects/{PROJECT}/comparisons"
    body = {"baseline_recording_id": recording, "candidate_run_id": str(candidate)}
    async with client() as http:
        queued = await http.post(url, json=body, headers=headers)
        assert queued.status_code == 202, queued.text
        replayed = await http.post(url, json=body, headers=headers)
        assert replayed.status_code == 202, replayed.text
        assert replayed.json() == queued.json()
        assert replayed.headers["Location"] == queued.headers["Location"]
        conflict = await http.post(url, json={**body, "candidate_run_id": str(run_id)},
                                   headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
    assert await count(engine, PROJECT, """
        SELECT count(*) FROM comparisons WHERE project_id = :project AND baseline_recording_id = :recording
    """, recording=UUID(recording)) == 1


def cross_project_mutations(project):
    run, job, key = new_uuid7(), new_uuid7(), new_uuid7()
    event = {"schema_version": "1", "event_id": str(new_uuid7()), "run_id": str(run),
             "stream_id": str(new_uuid7()), "sequence": 0, "type": "run.completed",
             "occurred_at": datetime.now(timezone.utc).isoformat(), "payload": {}}
    scoped = {"project_id": str(project)}
    return [
        ("admin", "PATCH", f"/v1/projects/{project}", None, {"retention_days": 7}),
        ("admin", "POST", f"/v1/projects/{project}/keys", None, {"name": "x", "scopes": ["runs:read"]}),
        ("admin", "DELETE", f"/v1/projects/{project}/keys/{key}", None, None),
        ("admin", "POST", f"/v1/projects/{project}/deletions", None,
         {"target_kind": "run", "target_id": str(run)}),
        ("admin", "POST", f"/v1/projects/{project}/jobs/{job}:cancel", None, None),
        ("admin", "POST", f"/v1/jobs/{job}:cancel", scoped, None),
        ("capture:write", "POST", f"/v1/projects/{project}/runs", None,
         {"agent_name": "a", "adapter": "adk", "adapter_version": "1"}),
        ("capture:write", "POST", f"/v1/projects/{project}/runs/{run}/events:batch", None,
         {"events": [event]}),
        ("capture:write", "POST", f"/v1/runs/{run}/events:batch", scoped, {"events": [event]}),
        ("capture:write", "POST", f"/v1/projects/{project}/runs/{run}:seal", None, None),
        ("capture:write", "POST", f"/v1/runs/{run}:seal", scoped, None),
        ("capture:write", "POST", f"/v1/projects/{project}/runs/{run}/artifacts", None,
         {"name": "a", "content_type": "text/plain", "content_base64": "YQ=="}),
        ("capture:write", "POST", f"/v1/runs/{run}/artifacts", scoped,
         {"name": "a", "content_type": "text/plain", "content_base64": "YQ=="}),
        ("runs:read", "POST", f"/v1/recordings/{new_uuid7()}/exports", scoped, {}),
        ("replay:write", "POST", f"/v1/projects/{project}/imports:verified", None,
         {"archive_base64": "YQ=="}),
        ("replay:write", "POST", f"/v1/projects/{project}/agent-versions", None,
         {"image": "registry.example/agent@sha256:" + "a" * 64, "entrypoint": "/app",
          "adapter": "adk", "adapter_version": "1"}),
        ("replay:write", "POST", f"/v1/projects/{project}/comparisons", None,
         {"baseline_recording_id": str(new_uuid7()), "candidate_run_id": str(run)}),
        ("replay:write", "POST", "/v1/comparisons", scoped,
         {"baseline_recording_id": str(new_uuid7()), "candidate_run_id": str(run)}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["granted_elsewhere", "nonexistent"])
async def test_every_project_scoped_mutation_rejects_a_foreign_key_identically(engine, target):
    app.state.engine = engine
    keys = {scope: await project_key(engine, PROJECT, [scope])
            for scope in ("admin", "capture:write", "runs:read", "replay:write")}
    project = OTHER_PROJECT if target == "granted_elsewhere" else new_uuid7()
    tables = ("runs", "api_keys", "deletion_requests", "agent_versions", "comparisons", "jobs")
    before = {table: await count(engine, OTHER_PROJECT,
                                 f"SELECT count(*) FROM {table} WHERE project_id = :project")
              for table in tables}
    async with client() as http:
        for scope, method, path, params, body in cross_project_mutations(project):
            headers = {**keys[scope], "Idempotency-Key": str(new_uuid7())}
            response = await http.request(method, path, params=params, json=body, headers=headers)
            label = f"{method} {path}"
            assert response.status_code == 401, (label, response.text)
            assert response.headers["WWW-Authenticate"] == "Bearer", label
            assert response.headers["content-type"] == "application/problem+json", label
            problem = response.json()
            assert {key: problem[key] for key in ("type", "title", "status", "code", "detail")} == {
                "type": "https://anvil.dev/problems/unauthenticated", "title": "Unauthenticated",
                "status": 401, "code": "unauthenticated", "detail": "unauthenticated"}, label
            assert problem["request_id"] == response.headers["X-Request-ID"], label
    assert before == {table: await count(engine, OTHER_PROJECT,
                                         f"SELECT count(*) FROM {table} WHERE project_id = :project")
                      for table in tables}


@pytest.mark.asyncio
async def test_a_capture_key_cannot_be_created_with_a_reading_replaying_or_admin_scope(engine):
    app.state.engine = engine
    admin = await project_key(engine, PROJECT, ["admin"])
    url = f"/v1/projects/{PROJECT}/keys"

    async def create(scopes):
        return await http.post(url, json={"name": f"capture-{new_uuid7()}", "scopes": scopes},
                               headers={**admin, "Idempotency-Key": str(new_uuid7())})

    async with client() as http:
        for other in ("suites:write", "suites:read", "admin"):
            refused = await create(["capture:write", other])
            assert refused.status_code == 400, refused.text
            assert refused.json()["code"] == "invalid_request"
        for scopes in (["capture:write"], ["capture:write", "metrics:read"]):
            created = await create(scopes)
            assert created.status_code == 201, created.text
            assert sorted(created.json()["scopes"]) == sorted(scopes)


@pytest.mark.asyncio
async def test_deletion_responses_match_the_published_contract(engine):
    app.state.engine = engine
    recording_id = await _sealed_baseline(engine, {"sku": "ABC"})
    async with project_connection(engine, PROJECT) as connection:
        run_id = (await connection.execute(text("""
            SELECT run_id FROM recordings WHERE project_id = :project AND id = :recording
        """), {"project": PROJECT, "recording": recording_id})).scalar_one()
    headers = {**await project_key(engine, PROJECT, ["admin"]), "Idempotency-Key": str(new_uuid7())}
    response, schema = accepted_schema("requestDeletion")
    assert "Location" in response["headers"]
    url = f"/v1/projects/{PROJECT}/deletions"
    body = {"target_kind": "run", "target_id": str(run_id)}
    async with client() as http:
        accepted = await http.post(url, json=body, headers=headers)
        assert accepted.status_code == 202, accepted.text
        assert list(published_validator(schema).iter_errors(accepted.json())) == []
        deletion_id = accepted.json()["deletion_id"]
        assert UUID7.match(deletion_id)
        assert accepted.headers["Location"] == accepted.json()["job_url"]

        retried = await http.post(url, json=body, headers=headers)
        assert retried.status_code == 202, retried.text
        assert retried.json() == accepted.json()
        assert retried.headers["Location"] == accepted.headers["Location"]

        status_url = f"/v1/projects/{PROJECT}/deletions/{deletion_id}"
        pending = await http.get(status_url, headers=headers)
        assert pending.status_code == 200, pending.text
        assert pending.json()["audit_event_id"] is None
        assert list(published_validator("Deletion").iter_errors(pending.json())) == []

        assert await process_deletion(engine, PROJECT, UUID(accepted.json()["job_id"]))
        done = await http.get(status_url, headers=headers)
        assert done.status_code == 200, done.text
        assert UUID7.match(done.json()["audit_event_id"])
        assert list(published_validator("Deletion").iter_errors(done.json())) == []
