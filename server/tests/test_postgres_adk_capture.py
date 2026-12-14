"""A real Google ADK run captured through the SDK, sealed and projected on PostgreSQL."""

import json
import os
import secrets
from uuid import UUID

import pytest

if os.environ.get("ANVIL_ADK_E2E") == "1":
    import google.adk  # noqa: F401  The ADK job must fail, not skip, without ADK.
else:
    pytest.importorskip("google.adk")

from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil import AsyncAnvilClient, RedactionPolicy
from anvil_adk import ADAPTER_VERSION
from anvil_adk.capture import SDKSink
from anvil_adk.plugin import CapturePlugin
from anvil_server import worker
from anvil_server.app import app
from anvil_server.database import project_connection

from test_postgres_capture import CURSOR_SECRET, LiveServer
from test_postgres_integration import PROJECT, _key, engine  # noqa: F401

SECRET = "sk-adk-e2e-" + secrets.token_hex(8)


class LookupModel(BaseLlm):
    """Deterministic model: call ``lookup`` once, then answer "done"."""

    model: str = "offline"

    async def generate_content_async(self, llm_request, stream=False):
        if any(part.function_response for content in llm_request.contents
               for part in content.parts or []):
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="done")]))
        else:
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(
                function_call=types.FunctionCall(id="call-1", name="lookup", args={"sku": SECRET}),
            )]))


def lookup(sku: str) -> dict:
    """Look up a SKU."""
    return {"sku": sku, "note": f"found {SECRET}"}


async def run_agent(plugin: CapturePlugin) -> None:
    service = InMemorySessionService()
    session = await service.create_session(app_name="adk_e2e", user_id="user")
    agent = LlmAgent(name="adk_e2e", model=LookupModel(), tools=[lookup])
    runner = Runner(app=App(name="adk_e2e", root_agent=agent, plugins=[plugin]),
                    session_service=service)
    try:
        async for _ in runner.run_async(
            user_id="user", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=f"find {SECRET}")]),
        ):
            pass
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_adk_run_is_redacted_sealed_and_projected(engine, monkeypatch):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    admin = await _key(engine, ["admin"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    policy = RedactionPolicy(allow=("/content", "/arguments", "/result", "/request", "/response"))

    with LiveServer(app) as endpoint:
        async with AsyncAnvilClient(endpoint, capture, project_id=str(PROJECT),
                                    redaction=policy) as sdk:
            async with sdk.run("adk-e2e", adapter="google-adk",
                               adapter_version=ADAPTER_VERSION) as run:
                await run_agent(CapturePlugin(SDKSink(run)))
            await sdk.flush(10)
            assert not sdk.status.incomplete, sdk.status
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sealed = await client.post(f"/v1/projects/{PROJECT}/runs/{run.run_id}:seal",
                                   headers={"Authorization": f"Bearer {capture}"})
        assert sealed.status_code == 202, sealed.text
        job_id = UUID(sealed.json()["job_id"])
        assert await worker.process_seal(engine, PROJECT, job_id)
        job = await client.get(f"/v1/projects/{PROJECT}/jobs/{job_id}",
                               headers={"Authorization": f"Bearer {admin}"})
        assert job.status_code == 200, job.text
        recording_id = UUID(job.json()["result_url"].rsplit("/", 1)[1])
        projection = await client.get(
            f"/v1/projects/{PROJECT}/recordings/{recording_id}/projection",
            headers={"Authorization": f"Bearer {reader}"})
        assert projection.status_code == 200, projection.text

    async with project_connection(engine, PROJECT) as connection:
        manifest = (await connection.execute(text("""
            SELECT manifest FROM recordings WHERE project_id = :project AND id = :id
        """), {"project": PROJECT, "id": recording_id})).scalar_one()
        payloads = (await connection.execute(text("""
            SELECT payload::text FROM events WHERE project_id = :project AND run_id = :run
        """), {"project": PROJECT, "run": UUID(run.run_id)})).scalars().all()

    assert manifest["capture_completeness"] == "sealed_complete"
    state = projection.json()["state"]
    assert state["capture_completeness"] == "sealed_complete"
    assert {"run.started", "message.created", "model.requested", "model.completed",
            "tool.requested", "tool.completed", "run.completed"} <= {
        event["type"] for event in state["events"]}
    assert len(payloads) == len(state["events"])
    for persisted in (*payloads, json.dumps(manifest), projection.text):
        assert SECRET not in persisted
    assert any("[REDACTED]" in payload for payload in payloads)
    assert "[REDACTED]" in projection.text
