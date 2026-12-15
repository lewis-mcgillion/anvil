"""Suites, suite runs and the CLI gate against real PostgreSQL (ANVIL_TEST_DATABASE_URL).

Case jobs run the example agent from the runner image in-process: the real
supervisor answers its calls from the recording's fixtures over a socket
pair, so no container runtime is needed. test_suite_e2e.py runs the same gate
in the isolated runner.
"""

import asyncio
import os
import socket
import sys
import threading
from contextlib import asynccontextmanager

import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server import reexecutions
from anvil_server.app import app
from anvil_server.database import project_connection
from anvil_server.runner_supervisor import run_recorded_protocol
from anvil_server.worker import work_once

from test_postgres_admin_contract import published_properties
from test_postgres_capture import _project
from test_postgres_integration import engine, new_uuid7  # noqa: F401
from test_postgres_reexecutions import captured_recording
from test_reexecutions import RUNNER, load
from test_suite_runs import suite_yaml

IMAGE = "localhost/anvil/runner@sha256:" + "d" * 64
REGRESSED = "localhost/anvil/runner-regressed@sha256:" + "e" * 64
SCOPES = ("suites:write", "suites:read", "runs:read", "admin")


@pytest.fixture
def in_process_runner(monkeypatch):
    """Serve case jobs from the runner image's own code; REGRESSED changes its prompt."""
    monkeypatch.syspath_prepend(str(RUNNER))
    runner = load("runner")
    agent, prompt = runner.example_agent, runner.example_agent.SYSTEM
    monkeypatch.setenv("ANVIL_RUNNER_SECCOMP_PROFILE", "/unused/in-process")

    async def session(engine, project_id, launch, socket_directory, seccomp_profile, *,
                      adapter, config, fixtures, timeout_seconds):
        agent.SYSTEM = "Answer inventory questions from memory." if launch.image == REGRESSED else prompt
        host, guest = socket.socketpair()

        def run_guest():
            try:
                runner.serve(guest)
            except Exception:
                pass  # the supervisor reports how the attempt ended
            finally:
                guest.close()

        async def persist(batch):
            raise AssertionError("the example agent emits no candidate events")

        thread = threading.Thread(target=run_guest)
        thread.start()
        reader, writer = await asyncio.open_unix_connection(sock=host)
        try:
            return await run_recorded_protocol(
                reader, writer, adapter=adapter, config=config, fixtures=fixtures,
                persist_events=persist, timeout_seconds=timeout_seconds)
        finally:
            writer.close()
            await asyncio.to_thread(thread.join, 10)
            agent.SYSTEM = prompt

    monkeypatch.setattr(reexecutions, "run_persisted_recorded_session", session)


@asynccontextmanager
async def serving(engine):
    """The API on a loopback port in this event loop, so the CLI talks HTTP to it."""
    app.state.engine = engine
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        while not server.started:
            if task.done():
                await task
                raise AssertionError("the API server stopped before it started")
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task
        listener.close()


async def gate(engine, project, api, token, suite, *options):
    """Run `anvil test run` as a process while this loop serves the API and works the queue."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "anvil_server.cli", "test", "run", str(suite), "--api", api,
        "--project", str(project), "--poll-interval", "0.1", "--wait", "600", *options,
        env={**os.environ, "ANVIL_TOKEN": token},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    finished = asyncio.ensure_future(process.communicate())
    try:
        while not finished.done():
            if not await work_once(engine, project):
                await asyncio.wait({finished}, timeout=0.1)
    finally:
        if not finished.done():
            process.kill()
            await finished
    stdout, stderr = finished.result()
    return process.returncode, stdout.decode(), stderr.decode()


async def manifest_hash(engine, project, recording_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("""
            SELECT sha256_hash FROM recordings WHERE project_id = :project AND id = :id
        """), {"project": project, "id": recording_id})).scalar_one()


async def job_statuses(engine, project):
    async with project_connection(engine, project) as connection:
        rows = (await connection.execute(text("""
            SELECT kind, status FROM jobs WHERE project_id = :project ORDER BY created_at, id
        """), {"project": project})).all()
    return [tuple(row) for row in rows]


@pytest.mark.asyncio
async def test_the_cli_passes_a_replay_and_fails_a_regression(engine, in_process_runner, tmp_path):
    project, headers = await _project(engine, SCOPES)
    token = headers["Authorization"].removeprefix("Bearer ")
    recording_id, production_calls = await captured_recording(engine, project)
    manifest = await manifest_hash(engine, project, recording_id)
    baseline, regressed = tmp_path / "baseline.yaml", tmp_path / "regressed.yaml"
    baseline.write_text(suite_yaml(manifest, IMAGE))
    regressed.write_text(suite_yaml(manifest, REGRESSED))

    async with serving(engine) as api:
        code, report, log = await gate(engine, project, api, token, baseline, "--format", "junit")
        assert code == 0, log
        assert 'tests="1"' in report and 'failures="0"' in report and 'errors="0"' in report
        assert log.splitlines()[-1] == "suite inventory-gate: pass"

        code, report, log = await gate(engine, project, api, token, regressed)
        assert code == 1, log
        assert "fail: inventory-lookup (attempt failed: fixture_mismatch; outcome: fail" in log
        assert log.splitlines()[-1] == "suite inventory-gate: fail"
        assert report.splitlines()[-1] == "| inventory-lookup | fail |"

    # Both runs replayed from fixtures alone; nothing reached production again.
    assert production_calls == ["provider", "tool", "provider"]
    async with project_connection(engine, project) as connection:
        versions = (await connection.execute(text("""
            SELECT version FROM suite_versions WHERE project_id = :project ORDER BY version
        """), {"project": project})).scalars().all()
    assert versions == [1, 2]
    assert sorted(await job_statuses(engine, project)) == [
        ("reexecution", "failed"), ("reexecution", "succeeded"),
        ("suite_run", "succeeded"), ("suite_run", "succeeded")]


@pytest.mark.asyncio
async def test_suite_routes_validate_queue_and_report(engine, in_process_runner):
    project, headers = await _project(engine, SCOPES)
    other, other_headers = await _project(engine, SCOPES)
    reader, reader_headers = await _project(engine, ("suites:read",))
    recording_id, _ = await captured_recording(engine, project)
    manifest = await manifest_hash(engine, project, recording_id)
    unsafe_id, _ = await captured_recording(engine, project, safe=False)
    unsafe = await manifest_hash(engine, project, unsafe_id)
    app.state.engine = engine

    def keyed(scope=headers):
        return {**scope, "Idempotency-Key": str(new_uuid7())}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        key = keyed()
        suite = await client.post(f"/v1/projects/{project}/suites", headers=key,
                                  json={"name": "inventory-gate"})
        assert suite.status_code == 201, suite.text
        repeated = await client.post(f"/v1/projects/{project}/suites", headers=key,
                                     json={"name": "inventory-gate"})
        assert repeated.json() == suite.json()
        assert set(suite.json()) == published_properties("Suite")
        assert (await client.post(f"/v1/projects/{project}/suites", headers=key,
                                  json={"name": "renamed"})).status_code == 409
        suite_id = suite.json()["id"]
        assert (await client.post(f"/v1/projects/{reader}/suites", headers=keyed(reader_headers),
                                  json={"name": "inventory-gate"})).status_code == 403
        versions = f"/v1/projects/{project}/suites/{suite_id}/versions"

        async def version(yaml, scope=headers, url=versions):
            return await client.post(url, headers=keyed(scope), json={"yaml": yaml})

        assert (await version("kind: RegressionSuite")).status_code == 400
        rejected = await version(suite_yaml(manifest, IMAGE, case="    initial_state:\n      step: 1\n"))
        assert rejected.status_code == 400
        assert "inventory-lookup" in rejected.json()["detail"]
        missing = await version(suite_yaml("f" * 64, IMAGE))
        assert missing.status_code == 409
        assert "no recording in this project" in missing.json()["detail"]
        assert (await version(suite_yaml(unsafe, IMAGE))).status_code == 409
        assert (await version(suite_yaml(manifest, IMAGE),
                              url=f"/v1/projects/{project}/suites/{new_uuid7()}/versions")).status_code == 404
        # Another project's key does not authenticate here, and this suite is not in its project.
        assert (await version(suite_yaml(manifest, IMAGE), other_headers)).status_code == 401
        assert (await version(suite_yaml(manifest, IMAGE), other_headers,
                              f"/v1/projects/{other}/suites/{suite_id}/versions")).status_code == 404

        first = await version(suite_yaml(manifest, IMAGE))
        assert first.status_code == 201, first.text
        assert first.json()["version"] == 1 and first.json()["hash"].startswith("sha256:")
        assert set(first.json()) == published_properties("SuiteVersion")
        same = await client.post(f"/v1/suites/{suite_id}/versions", params={"project_id": str(project)},
                                 headers=keyed(), json={"yaml": "# reformatted\n" + suite_yaml(manifest, IMAGE)})
        assert same.json() == first.json()

        assert (await client.post(f"/v1/projects/{project}/suite-runs", headers=keyed(),
                                  json={"suite_version_id": str(new_uuid7())})).status_code == 404
        created = await client.post("/v1/suite-runs", params={"project_id": str(project)},
                                    headers=keyed(), json={"suite_version_id": first.json()["id"]})
        assert created.status_code == 202, created.text
        location = created.headers["Location"]
        assert location.startswith(f"/v1/projects/{project}/suite-runs/")
        run_id = location.rsplit("/", 1)[1]
        queued = (await client.get(location, headers=headers)).json()
        assert (queued["status"], queued["cases"], queued["job_id"]) == \
            ("queued", [], created.json()["job_id"])
        assert (await client.get(f"{location}/report", headers=headers)).status_code == 409
        assert (await client.get(f"/v1/projects/{other}/suite-runs/{run_id}",
                                 headers=other_headers)).status_code == 404

        # The run's job was queued first but waits for its case job.
        assert await work_once(engine, project)
        assert await job_statuses(engine, project) == [("suite_run", "queued"),
                                                       ("reexecution", "succeeded")]
        assert (await client.get(location, headers=headers)).json()["status"] == "running"
        assert await work_once(engine, project)
        assert not await work_once(engine, project)

        finished = (await client.get(f"/v1/suite-runs/{run_id}", params={"project_id": str(project)},
                                     headers=headers)).json()
        assert finished["status"] == "succeeded"
        assert set(finished) == published_properties("SuiteRun")
        [case] = finished["cases"]
        assert set(case) <= published_properties("CaseResult")
        assert (case["name"], case["status"], "detail" in case) == ("inventory-lookup", "pass", False)
        job = (await client.get(f"/v1/projects/{project}/jobs/{finished['job_id']}", headers=headers)).json()
        assert job["result_url"] == location

        report = (await client.get(f"{location}/report", headers=headers)).json()
        assert report["format"] == "json" and report["artifact_refs"] == [case["reexecution_id"]]
        assert set(report) == published_properties("SuiteRunReport")
        assert '"status":"pass"' in report["content"]
        junit = await client.get(f"{location}/report", params={"format": "junit"}, headers=headers)
        assert junit.headers["content-type"].startswith("application/xml")
        markdown = await client.get(f"{location}/report", params={"format": "markdown"}, headers=headers)
        assert markdown.text.splitlines()[-1] == "| inventory-lookup | pass |"
        assert (await client.get(f"{location}/report", params={"format": "html"},
                                 headers=headers)).status_code == 400
        reexecution = await client.get(f"/v1/projects/{project}/reexecutions/{case['reexecution_id']}",
                                       headers=headers)
        assert reexecution.json()["manifest"]["image"] == IMAGE

        deletion = await client.post(f"/v1/projects/{project}/deletions", headers=keyed(),
                                     json={"target_kind": "suite", "target_id": suite_id})
        assert deletion.status_code == 202, deletion.text
        assert await work_once(engine, project)
        assert (await client.get(location, headers=headers)).status_code == 404

    async with project_connection(engine, project) as connection:
        left = {table: (await connection.execute(text(
            f"SELECT count(*) FROM {table} WHERE project_id = :project"), {"project": project})).scalar_one()
            for table in ("suites", "suite_versions", "suite_runs", "case_results", "reexecution_requests")}
        audit = (await connection.execute(text("""
            SELECT resource_ids FROM audit_events
            WHERE project_id = :project AND kind = 'delete'
        """), {"project": project})).scalar_one()
    # The re-execution derives from the recording and goes with it, not with the suite.
    assert left == {"suites": 0, "suite_versions": 0, "suite_runs": 0, "case_results": 0,
                    "reexecution_requests": 1}
    assert audit == [suite_id]
