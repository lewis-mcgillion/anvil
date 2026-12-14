"""HTTP contract for administration, import and idempotent mutations on PostgreSQL."""

import base64
import hashlib
import json
from datetime import datetime, timezone
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.bundles import export_bundle
from anvil_server.database import project_connection
from anvil_server.events import Event
from anvil_server.sealing import seal

from test_postgres_integration import PROJECT, engine, new_uuid7  # noqa: F401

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
