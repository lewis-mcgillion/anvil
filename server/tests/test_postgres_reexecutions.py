"""Re-execution routes against real PostgreSQL, activated by ANVIL_TEST_DATABASE_URL."""

from datetime import datetime, timezone
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.capture import create_run, ingest, seal_run
from anvil_server.database import project_connection
from anvil_server.events import Event

from test_postgres_capture import _project
from test_postgres_integration import engine, new_uuid7  # noqa: F401
from test_reexecutions import capture, load

IMAGE = "registry.example/runner@sha256:" + "d" * 64


async def captured_recording(engine, project, safe=True):
    """Capture one run of the example agent through the ingest path and seal it.

    Returns the recording ID and the production calls made while capturing.
    """
    agent = load("example_agent")
    run_id, stream_id = await create_run(engine, project, agent_name="example",
                                         adapter=agent.ADAPTER, adapter_version=agent.ADAPTER_VERSION)
    invocation, events, calls = new_uuid7(), [], []

    def emit(kind, payload):
        events.append(Event(schema_version="1", event_id=new_uuid7(), run_id=run_id,
                            stream_id=stream_id, sequence=len(events), type=kind,
                            occurred_at=datetime.now(timezone.utc), invocation_id=invocation,
                            payload={**payload, "redactions": [], "replay_safe": safe},
                            replay_safe=safe))

    capture(emit, agent, calls)
    emit("run.completed", {"outcome": "succeeded"})
    await ingest(engine, project, run_id, stream_id, events)
    return UUID((await seal_run(engine, project, run_id))["recording_id"]), calls


async def agent_version(client, project, headers, image=IMAGE):
    agent = load("example_agent")
    response = await client.post(f"/v1/projects/{project}/agent-versions", headers={
        **headers, "Idempotency-Key": str(new_uuid7())}, json={
        "image": image, "entrypoint": "/opt/anvil/runner.py",
        "adapter": agent.ADAPTER, "adapter_version": agent.ADAPTER_VERSION})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def body(recording_id, agent_version_id, **changes):
    return {"recording_id": str(recording_id), "agent_version_id": agent_version_id,
            "model_mode": "recorded", "fixture_matching": "strict", "initial_state": {}, **changes}


@pytest.mark.asyncio
async def test_create_and_read_reexecution(engine):
    project, headers = await _project(engine, ("replay:write", "runs:read"))
    recording_id, _ = await captured_recording(engine, project)
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await agent_version(client, project, headers)
        key = {**headers, "Idempotency-Key": str(new_uuid7())}
        created = await client.post("/v1/reexecutions", params={"project_id": str(project)},
                                    headers=key, json=body(recording_id, agent_id))
        assert created.status_code == 202, created.text
        assert created.json()["status"] == "queued"
        location = created.headers["Location"]
        assert location.startswith(f"/v1/projects/{project}/reexecutions/")

        repeated = await client.post(f"/v1/projects/{project}/reexecutions", headers=key,
                                     json=body(recording_id, agent_id))
        assert (repeated.status_code, repeated.json(), repeated.headers["Location"]) == (
            202, created.json(), location)
        changed = await client.post(f"/v1/projects/{project}/reexecutions", headers=key,
                                    json=body(recording_id, agent_id, seed=7))
        assert changed.status_code == 409

        read = await client.get(location, headers=headers)
        assert read.status_code == 200, read.text
        reexecution = read.json()
        assert reexecution["status"] == "queued"
        assert reexecution["job_id"] == created.json()["job_id"]
        assert reexecution["request"] == body(recording_id, agent_id)
        assert "manifest" not in reexecution
        by_id = await client.get(f"/v1/reexecutions/{reexecution['id']}",
                                 params={"project_id": str(project)}, headers=headers)
        assert by_id.json() == reexecution
    async with project_connection(engine, project) as connection:
        assert (await connection.execute(text("""
            SELECT kind FROM jobs WHERE project_id = :project AND id = :job
        """), {"project": project, "job": UUID(created.json()["job_id"])})).scalar_one() == "reexecution"


@pytest.mark.asyncio
async def test_reexecution_requests_fail_closed(engine):
    project, headers = await _project(engine, ("replay:write", "runs:read"))
    recording_id, _ = await captured_recording(engine, project)
    unsafe_id, _ = await captured_recording(engine, project, safe=False)
    reader, read_headers = await _project(engine, ("runs:read",))
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await agent_version(client, project, headers)

        async def create(payload, scope=headers, target=project):
            return (await client.post(f"/v1/projects/{target}/reexecutions", json=payload,
                                      headers={**scope, "Idempotency-Key": str(new_uuid7())})).status_code

        assert await create(body(recording_id, agent_id, model_mode="live")) == 400
        assert await create(body(recording_id, agent_id, initial_state={"step": 1})) == 400
        assert await create(body(recording_id, agent_id, unexpected=True)) == 400
        assert await create(body(new_uuid7(), agent_id)) == 404
        assert await create(body(recording_id, str(new_uuid7()))) == 404
        assert await create(body(unsafe_id, agent_id)) == 409
        assert await create(body(recording_id, agent_id), read_headers, reader) == 403
        missing_key = await client.post(f"/v1/projects/{project}/reexecutions", headers=headers,
                                        json=body(recording_id, agent_id))
        assert missing_key.status_code == 400
        unknown = await client.get(f"/v1/projects/{project}/reexecutions/{new_uuid7()}",
                                   headers=headers)
        assert unknown.status_code == 404
