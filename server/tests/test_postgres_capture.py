"""Capture contract against real PostgreSQL: SDK uploads, size bounds and quotas."""

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient

from anvil import AnvilClient, RedactionPolicy
from anvil_server.app import app

from test_postgres_integration import PROJECT, _key, engine  # noqa: F401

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
