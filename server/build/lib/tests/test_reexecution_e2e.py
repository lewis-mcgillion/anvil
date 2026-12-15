"""A captured run replayed by the worker in the real isolated runner.

Needs PostgreSQL (ANVIL_TEST_DATABASE_URL), Docker, a digest-pinned runner
image built from deploy/containers/runner.Dockerfile (ANVIL_RUNNER_IMAGE), the
runner seccomp profile (ANVIL_RUNNER_SECCOMP_PROFILE), and root, which the
supervisor needs to hand the socket directory to the sandbox user.
"""

import os
import shutil
import traceback
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server import reexecutions
from anvil_server.app import app
from anvil_server.attempt_provenance import load_evidence
from anvil_server.database import project_connection
from anvil_server.worker import work_once

from test_postgres_capture import _project
from test_postgres_integration import engine, new_uuid7  # noqa: F401
from test_postgres_reexecutions import agent_version, body, captured_recording

IMAGE = os.environ.get("ANVIL_RUNNER_IMAGE", "")
MISSING = [reason for missing, reason in (
    (not shutil.which("docker"), "Docker is not installed"),
    (not IMAGE, "ANVIL_RUNNER_IMAGE is not set"),
    (not os.environ.get("ANVIL_RUNNER_SECCOMP_PROFILE"), "ANVIL_RUNNER_SECCOMP_PROFILE is not set"),
    (os.geteuid() != 0, "the runner supervisor must run as root"),
) if missing]
pytestmark = pytest.mark.skipif(bool(MISSING), reason="; ".join(MISSING))


@pytest.mark.asyncio
async def test_worker_replays_captured_run_with_zero_production_calls(engine, monkeypatch):
    # Attempt evidence keeps only a failure code; keep the runner error for the report.
    errors = []
    session = reexecutions.run_persisted_recorded_session

    async def recorded_session(*args, **kwargs):
        try:
            return await session(*args, **kwargs)
        except Exception:
            errors.append(traceback.format_exc())
            raise

    monkeypatch.setattr(reexecutions, "run_persisted_recorded_session", recorded_session)
    project, headers = await _project(engine, ("replay:write", "runs:read"))
    recording_id, production_calls = await captured_recording(engine, project)
    assert production_calls == ["provider", "tool", "provider"]
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        agent_id = await agent_version(client, project, headers, IMAGE)
        created = await client.post(
            "/v1/reexecutions", params={"project_id": str(project)},
            headers={**headers, "Idempotency-Key": str(new_uuid7())},
            json=body(recording_id, agent_id, budgets={"wall_time_seconds": 60}))
        assert created.status_code == 202, created.text

        assert await work_once(engine, project)

        reexecution = (await client.get(created.headers["Location"], headers=headers)).json()
    job_id = UUID(created.json()["job_id"])
    async with project_connection(engine, project) as connection:
        evidence_id = (await connection.execute(text("""
            SELECT id FROM attempt_evidence WHERE project_id = :project AND job_id = :job
        """), {"project": project, "job": job_id})).scalar_one()
    evidence = await load_evidence(engine, project, job_id, evidence_id)

    assert (evidence["outcome"], evidence["failure_code"]) == ("succeeded", None), errors
    assert reexecution["status"] == "succeeded"
    assert reexecution["manifest"]["image"] == IMAGE
    assert reexecution["manifest"]["fixtures_hash"] == \
        "sha256:" + evidence["fixtures"]["fixtures_manifest_sha256"]
    # The supervisor's own counts: every call the runner made was served from
    # the recording, and no provider or production tool was reached.
    assert evidence["resources"] == {"model_calls": 2, "tool_calls": 1, "input_tokens": 40,
                                     "output_tokens": 10, "spend_micro_usd": 0}
    assert evidence["fixtures"]["consumed"] == 3
    assert evidence["fixtures"]["provider_calls"] == 0
    assert production_calls == ["provider", "tool", "provider"]
