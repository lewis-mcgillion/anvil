"""Capture contract against real PostgreSQL: SDK uploads, size bounds and quotas."""

import asyncio
import base64
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil import AnvilClient, RedactionPolicy
from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.bundles import MAX_ARTIFACT
from anvil_server.database import project_connection
from anvil_server.events import MAX_EVENT_BYTES, MAX_RUN_BYTES

from test_postgres_integration import PROJECT, _key, engine, new_uuid7  # noqa: F401

ORGANIZATION = "0199b167-0000-7000-8000-000000000001"

FIXTURE = Path(__file__).parents[2] / "fixtures/conformance/v1/parallel-calls.json"
CURSOR_SECRET = b"0123456789abcdef0123456789abcdef"


class LiveServer:
    def __init__(self, application):
        self.server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0,
                                                    log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/v1"

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)


def _replay_fixture(run) -> list[str]:
    """Emit the conformance fixture's tool calls through the public SDK hooks."""
    fixture = json.loads(FIXTURE.read_text())
    ids = []
    for event in fixture["events"]:
        payload = event["payload"]
        if event["type"] == "tool.requested":
            ids.append(run.tool_requested(payload["tool_name"], payload["arguments"]))
        elif event["type"] == "tool.completed":
            ids.append(run.tool_completed(payload["tool_name"], {}, payload["result"]))
    return ids


@pytest.mark.asyncio
async def test_sdk_exporter_uploads_fixture_to_real_server(engine, monkeypatch):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    policy = RedactionPolicy(allow=("/arguments", "/result"))

    def upload(endpoint):
        with AnvilClient(endpoint, capture, project_id=str(PROJECT), redaction=policy) as sdk:
            with sdk.run("fixture-agent") as run:
                emitted = _replay_fixture(run)
            sdk.flush(timeout=10)
            assert not sdk.status.incomplete, sdk.status
        return run.run_id, emitted

    with LiveServer(app) as endpoint:
        run_id, emitted = await asyncio.to_thread(upload, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run_id}/events",
                                    params={"project_id": str(PROJECT), "limit": 500},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    stored = response.json()["items"]
    stored_ids = [item["event_id"] for item in stored]
    assert len(stored_ids) == len(emitted) + 2
    assert set(emitted) <= set(stored_ids)
    assert [item["type"] for item in stored][0] == "run.started"
    assert [item["type"] for item in stored][-1] == "run.completed"
    assert [item["sequence"] for item in stored] == list(range(len(stored)))


async def _project(engine, scopes=("capture:write",)):
    """A fresh project and key, so size and quota state never leaks between tests."""
    project, principal, key_id, token = new_uuid7(), new_uuid7(), new_uuid7(), issue_key()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO projects(id, organization_id, slug, name)
            VALUES (:id, :organization, :slug, 'capture')
        """), {"id": project, "organization": ORGANIZATION, "slug": "p" + project.hex[:20]})
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'service')
        """), {"id": principal, "organization": ORGANIZATION, "subject": str(principal)})
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash,
              CAST(:scopes AS text[]))
        """), {"id": key_id, "organization": ORGANIZATION, "project": project,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token), "scopes": list(scopes)})
    return project, {"Authorization": f"Bearer {token}"}


async def _open_run(client, project, headers):
    response = await client.post(f"/v1/projects/{project}/runs", headers={
        **headers, "Idempotency-Key": str(new_uuid7())},
        json={"agent_name": "agent", "adapter": "manual", "adapter_version": "1"})
    assert response.status_code == 201, response.text
    return response.json()["id"], response.json()["stream_id"]


def _event(run_id, stream_id, sequence, payload):
    return {"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
            "stream_id": stream_id, "sequence": sequence, "type": "message.created",
            "occurred_at": datetime.now(timezone.utc).isoformat(), "payload": payload}


def _artifact(size, name):
    return {"name": name, "content_type": "application/octet-stream",
            "content_base64": base64.b64encode(os.urandom(size)).decode()}


@pytest_asyncio.fixture
async def api(engine):
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _too_large(response):
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "payload_too_large"


async def _event_count(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text(
            "SELECT count(*) FROM events WHERE project_id = :project AND run_id = :run"),
            {"project": project, "run": run_id})).scalar_one()


@pytest.mark.asyncio
async def test_oversized_event_is_413_without_partial_write(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    small = _event(run_id, stream_id, 0, {"content": "ok"})
    large = _event(run_id, stream_id, 1, {"content": "x" * MAX_EVENT_BYTES})
    response = await api.post(f"/v1/runs/{run_id}/events:batch", params={"project_id": str(project)},
                              headers=headers, json={"events": [small, large]})
    _too_large(response)
    assert await _event_count(engine, project, run_id) == 0


@pytest.mark.asyncio
async def test_oversized_artifact_is_413(engine, api):
    project, headers = await _project(engine)
    run_id, _ = await _open_run(api, project, headers)
    url = f"/v1/runs/{run_id}/artifacts"
    _too_large(await api.post(url, params={"project_id": str(project)}, headers=headers,
                              json=_artifact(MAX_ARTIFACT + 1, "big.bin")))
    accepted = await api.post(url, params={"project_id": str(project)}, headers=headers,
                              json=_artifact(1024, "small.bin"))
    assert accepted.status_code == 201, accepted.text


@pytest.mark.asyncio
async def test_run_over_64_mib_is_413_for_events_and_artifacts(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    scope = {"project_id": str(project)}
    for index in range(MAX_RUN_BYTES // MAX_ARTIFACT):
        response = await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                                  json=_artifact(MAX_ARTIFACT, f"part-{index}.bin"))
        assert response.status_code == 201, response.text
    _too_large(await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                              json=_artifact(1, "one-more.bin")))
    _too_large(await api.post(f"/v1/runs/{run_id}/events:batch", params=scope, headers=headers,
                              json={"events": [_event(run_id, stream_id, 0, {"content": "x"})]}))
    assert await _event_count(engine, project, run_id) == 0
