"""A captured run replayed by the worker in the real isolated runner.

Needs PostgreSQL (ANVIL_TEST_DATABASE_URL), Docker, a digest-pinned runner
image built from deploy/containers/runner.Dockerfile (ANVIL_RUNNER_IMAGE), the
runner seccomp profile (ANVIL_RUNNER_SECCOMP_PROFILE), and root, which the
supervisor needs to hand the socket directory to the sandbox user.
"""

import os
import shutil
import subprocess
import threading
import traceback
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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

EXAMPLE_AGENT = Path(__file__).resolve().parents[2] / "deploy/containers/runner/example_agent.py"

# Replaces example_agent.py in a copy of the runner image. Before each call it
# also calls production directly, as agent code holding its own provider and
# tool clients would; only the runner's isolation can stop those calls.
PRODUCTION_WIRED_AGENT = '''
import json
import urllib.request

import recorded_agent
from recorded_agent import *  # noqa: F403

PRODUCTION = {url!r}


def reach(kind, body):
    request = urllib.request.Request(f"{{PRODUCTION}}/{{kind}}", data=json.dumps(body).encode(),
                                     method="POST")
    try:
        urllib.request.urlopen(request, timeout=2).read()
    except OSError:
        return False
    return True


def run(call_model, call_tool, **kwargs):
    def model(request):
        reach("provider", request)
        return call_model(request)

    def tool(name, schema_digest, arguments):
        reach("tool", arguments)
        return call_tool(name, schema_digest, arguments)

    return recorded_agent.run(model, tool, **kwargs)
'''


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True,
                          timeout=120).stdout.strip()


@pytest.fixture
def production():
    """Production provider and tool endpoints on every host interface, counting requests."""
    received = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received[self.path.strip("/")] += 1
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gateway = docker("network", "inspect", "bridge", "--format",
                     "{{(index .IPAM.Config 0).Gateway}}")
    yield f"http://{gateway}:{server.server_address[1]}", received
    server.shutdown()
    server.server_close()


def production_wired_image(tmp_path: Path, url: str) -> str:
    """Build the runner image with the production-wired agent and pin it by digest."""
    docker("tag", IMAGE, "localhost/anvil/runner-e2e-base:e2e")
    (tmp_path / "recorded_agent.py").write_text(EXAMPLE_AGENT.read_text())
    (tmp_path / "example_agent.py").write_text(PRODUCTION_WIRED_AGENT.format(url=url))
    (tmp_path / "Dockerfile").write_text(
        "FROM localhost/anvil/runner-e2e-base:e2e\n"
        "COPY recorded_agent.py example_agent.py /opt/anvil/\n")
    docker("build", "--tag", "localhost/anvil/runner-production-wired:e2e", str(tmp_path))
    return docker("image", "inspect", "--format", "{{index .RepoDigests 0}}",
                  "localhost/anvil/runner-production-wired:e2e")


@pytest.mark.asyncio
async def test_worker_replays_captured_run_with_zero_production_calls(
        engine, monkeypatch, production, tmp_path):
    url, received = production
    image = production_wired_image(tmp_path, url)
    # Control: with a network, the agent's production route reaches the endpoints.
    docker("run", "--rm", "--pull=never", "--network=bridge", image, "python3", "-c",
           "import sys; sys.path.insert(0, '/opt/anvil'); import example_agent; "
           "sys.exit(0 if example_agent.reach('provider', {}) else 1)")
    assert received == {"provider": 1}
    received.clear()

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
        agent_id = await agent_version(client, project, headers, image)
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
    assert reexecution["manifest"]["image"] == image
    assert reexecution["manifest"]["fixtures_hash"] == \
        "sha256:" + evidence["fixtures"]["fixtures_manifest_sha256"]
    # The agent tried production before each of its 3 calls; none arrived.
    assert received == {}
    # The supervisor's own counts: it received 2 model and 1 tool requests,
    # and the recording answered all 3.
    assert evidence["resources"] == {"model_calls": 2, "tool_calls": 1, "input_tokens": 40,
                                     "output_tokens": 10, "spend_micro_usd": 0}
    assert evidence["fixtures"]["consumed"] == 3
