"""Database-outage, disk-full, high-load and cancellation drills against a real API and PostgreSQL.

The outage drill stops and restarts PostgreSQL itself, so it runs only when
both ANVIL_DRILL_DATABASE_STOP and ANVIL_DRILL_DATABASE_START name the commands
that do so. The disk-full drill moves every table onto a capped volume and fills
it, so it runs only when ANVIL_DRILL_ADMIN_DATABASE_URL names a superuser
connection and ANVIL_DRILL_CAPPED_DIRECTORY an empty directory on a small
filesystem the database server can write. Neither runs alongside other tests
that share the database. The high-load and cancellation drills need only
ANVIL_TEST_DATABASE_URL and run as any user, so CI's non-root PostgreSQL job
runs them.
"""

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from anvil_server import reexecutions, runner_policy, runner_supervisor
from anvil_server.app import app
from anvil_server.database import project_connection
from anvil_server.identifiers import new_uuid7
from anvil_server.jobs import JobQueue
from anvil_server.worker import work_once
from benchmarks.ingest import PROSE
from failure_drills import (cancel_runner, database_commands, drill, drive_capture_load, fill_disk,
                            free_disk,
                            postgres_version, process_alive, restore_disk, start_database,
                            stop_database)
from test_postgres_capture import CURSOR_SECRET, LiveServer, _project, _project_headers
from test_postgres_integration import engine  # noqa: F401


@pytest.fixture
def live_api(monkeypatch):
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    return monkeypatch


async def _open_run(client, project):
    response = await client.post(f"/projects/{project}/runs", headers={"Idempotency-Key": str(new_uuid7())},
                                 json={"agent_name": "drill", "adapter": "manual", "adapter_version": "1"})
    assert response.status_code == 201, response.text
    return response.json()["id"], response.json()["stream_id"]


def _batch(run_id, stream_id, first, count):
    return {"events": [{"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
                        "stream_id": stream_id, "sequence": sequence, "type": "message.created",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "payload": {"role": "assistant", "content": f"event {sequence}"}}
                       for sequence in range(first, first + count)]}


async def _stored(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("""
            SELECT (SELECT count(*) FROM events WHERE project_id = :project AND run_id = :run),
                   (SELECT capture_status FROM runs WHERE project_id = :project AND id = :run),
                   (SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run)
        """), {"project": project, "run": run_id})).one()


async def _outcome(request):
    """The status and problem code of a response, or the transport error instead of one."""
    try:
        response = await request
    except httpx.TransportError as error:
        return {"status": None, "error": type(error).__name__}
    body = response.json() if response.headers.get("content-type", "").endswith("json") else {}
    return {"status": response.status_code, "code": body.get("code")}


@pytest.mark.asyncio
@pytest.mark.skipif(database_commands() is None,
                    reason="set both ANVIL_DRILL_DATABASE_STOP and ANVIL_DRILL_DATABASE_START")
async def test_database_outage_fails_explicitly_and_recovers(engine, live_api, request):
    project, headers = await _project(engine)
    with drill("database_outage", request.node) as evidence, LiveServer(app) as endpoint:
        async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=30) as client:
            run_id, stream_id = await _open_run(client, project)
            ingest = f"/projects/{project}/runs/{run_id}/events:batch"
            assert (await client.post(ingest, json=_batch(run_id, stream_id, 0, 10))).status_code == 200
            pending = _batch(run_id, stream_id, 10, 10)

            stop_database()
            try:
                during = {"ingest": await _outcome(client.post(ingest, json=pending)),
                          "seal": await _outcome(client.post(f"/projects/{project}/runs/{run_id}:seal")),
                          "ready": await _outcome(client.get("/health/ready"))}
                evidence["during_outage"] = during
            finally:
                restarted = time.monotonic()
                start_database()

            for _ in range(120):
                retried = await client.post(ingest, json=pending)
                if retried.status_code == 200:
                    break
                await asyncio.sleep(0.5)
            evidence["restart_to_accepted_seconds"] = round(time.monotonic() - restarted, 3)
            evidence["retry"] = {"status": retried.status_code, "body": retried.json()}

        assert during["ingest"] == {"status": 503, "code": "not_ready"}, during
        assert during["seal"] == {"status": 503, "code": "not_ready"}, during
        assert during["ready"] == {"status": 503, "code": "not_ready"}, during
        # The retry stores the batch once: nothing reached the database during the outage.
        assert retried.json() == {"accepted": 10, "duplicates": 0}
        events, capture, recordings = await _stored(engine, project, run_id)
        evidence["after_recovery"] = {"events": events, "capture_status": capture, "recordings": recordings}
        evidence["postgres"] = await postgres_version(engine)
        assert (events, capture, recordings) == (20, "open", 0)


@pytest.mark.asyncio
async def test_capture_overload_throttles_with_retry_after_and_bounded_memory(engine, live_api, request):
    project, headers = await _project(engine)
    # 5,000 events/s from eight lanes against one capture slot. A fast host
    # serves 1,000 events/s without two batches ever overlapping, so only a
    # rate above what one API process can serve makes the overload certain.
    # The server must refuse the excess with 429 and Retry-After, not queue it.
    live_api.setenv("ANVIL_CAPTURE_MAX_IN_FLIGHT", "1")
    with drill("high_load", request.node) as evidence, LiveServer(app) as endpoint:
        async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=60,
                                     limits=httpx.Limits(max_connections=9)) as client:
            before = _resident_bytes()
            load = await drive_capture_load(client, str(project), rate=5000, seconds=2, lanes=8)
        rss = load.pop("server_rss_bytes")
        evidence.update({key: load[key] for key in (
            "target_events_per_second", "scheduled_seconds", "lanes", "batches", "accepted",
            "throttled", "retry_after_seconds", "elapsed_seconds", "achieved_events_per_second")})
        evidence["latency_from_due_ms"] = {key: load["latency_from_due_ms"][key] for key in ("p50", "p95", "max")}
        evidence["process_rss_bytes"] = {"before": before, "max": rss["max"]}
        evidence["postgres"] = await postgres_version(engine)

        assert load["throttled"] > 0
        assert load["retry_after_seconds"] and all(int(value) >= 1 for value in load["retry_after_seconds"])
        assert load["accepted"] == load["batches"] * 100 == 10_000
        async with project_connection(engine, project) as connection:
            assert (await connection.execute(text("SELECT count(*) FROM events WHERE project_id = :project"),
                                             {"project": project})).scalar_one() == 10_000
        # A ceiling, not a proof of boundedness over hours: the process running
        # the client and the server grows by less than 64 MiB under 20 MB of load.
        assert rss["max"] - before < 64 * 1024 * 1024, rss


def _resident_bytes():
    return next(int(line.split()[1]) * 1024 for line in open("/proc/self/status")
                if line.startswith("VmRSS:"))


def _prose_batch(run_id, stream_id, first, count):
    """2 KiB assistant messages, so a batch needs new pages rather than space left in old ones."""
    return {"events": [{"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
                        "stream_id": stream_id, "sequence": sequence, "type": "message.created",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "payload": {"role": "assistant", "content": PROSE[:2000]}}
                       for sequence in range(first, first + count)]}


def _completed(run_id, stream_id, sequence):
    return {"events": [{"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
                        "stream_id": stream_id, "sequence": sequence, "type": "run.completed",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "payload": {"outcome": "succeeded"}}]}


async def _job(engine, project, job_id):
    job = await JobQueue(engine, timedelta(seconds=30)).get(project, UUID(job_id))
    return {key: job[key] for key in ("status", "outcome", "attempts", "error")}


async def _seal_and_work(client, engine, project, run_id):
    """Request a seal and let one in-process worker tick take it; the job and any worker error."""
    response = await client.post(f"/projects/{project}/runs/{run_id}:seal")
    if response.status_code != 202:
        body = response.json() if response.headers.get("content-type", "").endswith("json") else {}
        return {"request": {"status": response.status_code, "code": body.get("code")}}
    outcome = {"request": {"status": 202}, "job_id": response.json()["job_id"]}
    try:
        await work_once(engine, project, sweep=False)
    except Exception as error:  # The drill records a worker that dies; it does not hide it.
        outcome["worker_error"] = type(error).__name__
    outcome["job"] = await _job(engine, project, outcome["job_id"])
    return outcome


@pytest.mark.asyncio
@pytest.mark.skipif(not (os.environ.get("ANVIL_DRILL_ADMIN_DATABASE_URL")
                         and os.environ.get("ANVIL_DRILL_CAPPED_DIRECTORY")),
                    reason="set ANVIL_DRILL_ADMIN_DATABASE_URL and ANVIL_DRILL_CAPPED_DIRECTORY")
async def test_disk_full_fails_explicitly_without_a_corrupt_manifest_and_recovers(
        engine, live_api, request, caplog):
    admin = os.environ["ANVIL_DRILL_ADMIN_DATABASE_URL"]
    project, headers = await _project(engine)
    with drill("disk_full", request.node) as evidence, LiveServer(app) as endpoint:
        async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=30) as client:
            run_id, stream_id = await _open_run(client, project)
            ingest = f"/projects/{project}/runs/{run_id}/events:batch"
            assert (await client.post(ingest, json=_batch(run_id, stream_id, 0, 10))).status_code == 200
            pending = _prose_batch(run_id, stream_id, 10, 100)
            # A second run is complete and its seal is queued before the disk
            # fills, so a worker seals it on the full disk.
            queued_run, queued_stream = await _open_run(client, project)
            for batch in (_prose_batch(queued_run, queued_stream, 0, 100), _completed(queued_run, queued_stream, 100)):
                assert (await client.post(f"/projects/{project}/runs/{queued_run}/events:batch",
                                          json=batch)).status_code == 200
            queued = await client.post(f"/projects/{project}/runs/{queued_run}:seal")
            assert queued.status_code == 202, queued.text
            before = _resident_bytes()
            try:
                evidence["fill"] = await fill_disk(admin, os.environ["ANVIL_DRILL_CAPPED_DIRECTORY"])
                caplog.clear()
                with caplog.at_level(logging.ERROR, logger="anvil_server"):
                    during = {"ingest": await _outcome(client.post(ingest, json=pending)),
                              "ready": await _outcome(client.get("/health/ready"))}
                    queued_seal = {"job_id": queued.json()["job_id"]}
                    try:
                        await work_once(engine, project, sweep=False)
                    except Exception as error:  # Recorded, not hidden: a worker that dies on a full disk.
                        queued_seal["worker_error"] = type(error).__name__
                    queued_seal["job"] = await _job(engine, project, queued_seal["job_id"])
                    queued_seal["stored"] = dict(zip(("events", "capture_status", "recordings"),
                                                     await _stored(engine, project, queued_run)))
                    during["queued_seal"] = queued_seal
                logged = caplog.text
                during["server_log_names_disk_full"] = "DiskFullError" in logged
                events, capture, recordings = await _stored(engine, project, run_id)
                during["stored"] = {"events": events, "capture_status": capture, "recordings": recordings}
                evidence["during_full_disk"] = during
                full_rss = _resident_bytes()
                evidence["process_rss_bytes"] = {"before": before, "while_full": full_rss}

                await free_disk(admin)
                freed = time.monotonic()
                retried = await client.post(ingest, json=pending)
                evidence["freed_to_accepted_seconds"] = round(time.monotonic() - freed, 3)
                evidence["retry"] = {"status": retried.status_code, "body": retried.json()}
                completed = await client.post(ingest, json=_completed(run_id, stream_id, 110))
                evidence["after_free"] = {"completed_status": completed.status_code,
                                          "seal": await _seal_and_work(client, engine, project, run_id)}
                async with project_connection(engine, project) as connection:
                    recording = (await connection.execute(text("""
                        SELECT manifest, sha256_hash FROM recordings WHERE project_id = :project AND run_id = :run
                    """), {"project": project, "run": run_id})).mappings().all()
                stored_after = await _stored(engine, project, run_id)
                evidence["after_free"]["stored"] = dict(zip(("events", "capture_status", "recordings"), stored_after))
                if queued_seal["job"]["status"] == "failed":
                    queued_seal["after_free"] = await _seal_and_work(client, engine, project, queued_run)
                async with project_connection(engine, project) as connection:
                    queued_recording = (await connection.execute(text("""
                        SELECT manifest, sha256_hash FROM recordings WHERE project_id = :project AND run_id = :run
                    """), {"project": project, "run": queued_run})).mappings().all()
            finally:
                await restore_disk(admin)
            evidence["postgres"] = await postgres_version(engine)

        # The manifest checks are recorded before they are asserted, so the
        # record holds their result whether they pass or not.
        evidence["after_free"]["manifest"] = _manifest_check(recording)
        during["queued_seal"]["manifest"] = _manifest_check(queued_recording)

        # Storage error: the batch is refused with an explicit problem, nothing of
        # it is stored, and the server's log names the full disk.
        assert during["ingest"]["status"] >= 500 and during["ingest"]["code"], during
        assert during["server_log_names_disk_full"], logged[-2000:]
        assert during["stored"] == {"events": 10, "capture_status": "open", "recordings": 0}, during
        # No missing failed state and no corrupt manifest: the seal a worker runs
        # on the full disk either completes with a manifest that verifies or
        # fails, leaving the run open with no recording; once space is freed the
        # run is sealed exactly once.
        job = queued_seal["job"]
        assert job["status"] in {"succeeded", "failed"}, queued_seal
        if job["status"] == "failed":
            assert queued_seal["stored"] == {"events": 101, "capture_status": "open", "recordings": 0}, queued_seal
            assert queued_seal["after_free"]["job"]["status"] == "succeeded", queued_seal
        assert queued_seal["manifest"] == {"recordings": 1, "event_count": 101, "sha256_matches": True}, queued_seal
        # Bounded memory: a ceiling, not a proof over hours.
        assert full_rss - before < 64 * 1024 * 1024, evidence["process_rss_bytes"]
        # Recovery: the refused batch is stored once and the run seals with a manifest that verifies.
        assert retried.json() == {"accepted": 100, "duplicates": 0}
        assert evidence["after_free"]["seal"]["job"]["status"] == "succeeded", evidence["after_free"]
        assert stored_after == (111, "sealed_complete", 1)
        assert evidence["after_free"]["manifest"] == {"recordings": 1, "event_count": 111,
                                                      "sha256_matches": True}, evidence["after_free"]


def _manifest_check(recordings):
    """How many recordings a run has and whether the first one's manifest hashes to its stored SHA-256."""
    if not recordings:
        return {"recordings": 0}
    manifest = recordings[0]["manifest"]
    rehashed = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"recordings": len(recordings), "event_count": manifest["event_count"],
            "sha256_matches": rehashed == recordings[0]["sha256_hash"]}

SYNTHETIC_RUNNER = Path(__file__).resolve().parent / "synthetic_runner.py"
RUNNER_IMAGE = "registry.example/runner@sha256:" + "d" * 64
CANCELLATION_TARGET_SECONDS = 10  # docs/architecture.md: runner cancellation within 10 seconds
# The attempt polls for a cancel every second (#462); 30 seconds after the
# cancel is well past the target. The wall-time budget is longer still, so its
# timeout cannot be what stops the runner.
OBSERVE_SECONDS = 30
WALL_TIME_SECONDS = 120


async def _ready(path, worker, errors, timeout=30):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if worker.done():
            raise AssertionError(f"the worker finished before the runner reached its tool wait: {errors}")
        if time.monotonic() > deadline:
            raise TimeoutError("the synthetic runner never reached its tool wait")
        await asyncio.sleep(0.05)
    return json.loads(path.read_text())


@pytest.mark.asyncio
async def test_cancelled_reexecution_stops_its_runner_and_reclaims_the_socket(
        engine, live_api, request, tmp_path):
    from test_postgres_reexecutions import captured_recording
    from test_reexecutions import load

    project, headers = await _project(engine, ("replay:write", "runs:read"))
    admin = await _project_headers(engine, project, ("admin",))
    recording_id, _ = await captured_recording(engine, project)
    # A Unix socket path is limited to 107 bytes, which pytest's tmp_path can exceed.
    socket_root = tempfile.TemporaryDirectory(prefix="anvil-drill-", dir="/tmp")
    request.addfinalizer(socket_root.cleanup)
    sockets = Path(socket_root.name)
    sockets.chmod(0o755)
    ready = tmp_path / "runner.json"
    profile = tmp_path / "seccomp.json"
    profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": []}))
    profile.chmod(0o644)
    live_api.setenv("ANVIL_RUNNER_SECCOMP_PROFILE", str(profile))
    live_api.setenv("ANVIL_RUNNER_SOCKET_ROOT", str(sockets))
    # Production pins the sandbox identity to 65534:65534, which only root can
    # chown the socket to. The drill uses the identity it runs as, so it takes
    # the same supervisor, chown and cancel path as a non-root CI job.
    live_api.setattr(runner_policy, "SANDBOX_UID", os.geteuid())
    live_api.setattr(runner_policy, "SANDBOX_GID", os.getegid())
    # No container runtime: every isolation check on the launch, the socket and
    # the seccomp profile still runs, then the synthetic runner starts where
    # `docker run` would, in its own process group.
    checked = runner_policy.container_arguments

    def synthetic(launch, socket_directory, seccomp_profile):
        checked(launch, socket_directory, seccomp_profile)
        return (sys.executable, str(SYNTHETIC_RUNNER), str(socket_directory), str(ready))

    async def no_image_store(launch):
        launch.validate()

    live_api.setattr(runner_policy, "container_arguments", synthetic)
    live_api.setattr(runner_supervisor, "verify_local_runner_image", no_image_store)
    # Attempt evidence keeps only a failure code; keep the runner error for the report.
    errors = []
    session = reexecutions.run_persisted_recorded_session

    async def recorded_session(*args, **kwargs):
        try:
            return await session(*args, **kwargs)
        except Exception:
            errors.append(traceback.format_exc())
            raise

    live_api.setattr(reexecutions, "run_persisted_recorded_session", recorded_session)
    agent = load("example_agent")

    worker = runner = None
    try:
        with drill("cancellation", request.node) as evidence, LiveServer(app) as endpoint:
            async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=30) as client:
                created = await client.post(f"/projects/{project}/agent-versions", headers={
                    "Idempotency-Key": str(new_uuid7())}, json={
                    "image": RUNNER_IMAGE, "entrypoint": "/opt/anvil/runner.py",
                    "adapter": agent.ADAPTER, "adapter_version": agent.ADAPTER_VERSION})
                assert created.status_code == 201, created.text
                queued = await client.post(f"/projects/{project}/reexecutions", headers={
                    "Idempotency-Key": str(new_uuid7())}, json={
                    "recording_id": str(recording_id), "agent_version_id": created.json()["id"],
                    "model_mode": "recorded", "fixture_matching": "strict", "initial_state": {},
                    "budgets": {"wall_time_seconds": WALL_TIME_SECONDS}})
                assert queued.status_code == 202, queued.text
                job_id = queued.json()["job_id"]

                worker = asyncio.create_task(work_once(engine, project, sweep=False))
                runner = await _ready(ready, worker, errors)
                evidence["runner_waiting"] = {"model_response": runner["model_response"],
                                              "socket_directories": len(list(sockets.iterdir()))}
                cancelled = time.monotonic()
                evidence["cancel_response"] = await cancel_runner(client, project, job_id, admin)
                stopped = None
                while time.monotonic() - cancelled < OBSERVE_SECONDS and not (worker.done() and stopped is not None):
                    if stopped is None and not (process_alive(runner["runner_pid"])
                                                or process_alive(runner["tool_pid"])):
                        stopped = round(time.monotonic() - cancelled, 3)
                    await asyncio.sleep(0.02)
                job = await _job(engine, project, job_id)
                async with project_connection(engine, project) as connection:
                    attempts = (await connection.execute(text("""
                        SELECT evidence FROM attempt_evidence WHERE project_id = :project AND job_id = :job
                    """), {"project": project, "job": UUID(job_id)})).scalars().all()
            evidence.update({
                "observed_seconds_after_cancel": round(time.monotonic() - cancelled, 3),
                "cancel_to_runner_exit_seconds": stopped, "worker_finished": worker.done(),
                "job": job, "attempt_outcomes": [attempt["outcome"] for attempt in attempts],
                "runner_alive": process_alive(runner["runner_pid"]),
                "tool_alive": process_alive(runner["tool_pid"]),
                "socket_directories": [path.name for path in sockets.iterdir()],
                "runner_errors": [error.strip().splitlines()[-1] for error in errors],
                "wall_time_budget_seconds": WALL_TIME_SECONDS,
                "container_runtime": "none: synthetic runner process in place of docker run",
                "sandbox_identity": f"{runner_policy.SANDBOX_UID}:{runner_policy.SANDBOX_GID}",
                "postgres": await postgres_version(engine)})

            assert evidence["cancel_response"]["body"]["status"] == "cancelling", evidence["cancel_response"]
            # Stop condition: the runner must not survive the cancellation timeout.
            assert stopped is not None and stopped <= CANCELLATION_TARGET_SECONDS, evidence
            assert worker.done(), evidence
            assert (job["status"], job["outcome"]) == ("cancelled", "cancelled"), job
            assert [attempt["outcome"] for attempt in attempts] == ["cancelled"], attempts
            assert evidence["socket_directories"] == []
    finally:
        # A drill that fails must not leave its runner behind for the next test:
        # kill it (after the drill counted it) and let the worker finish.
        if runner is not None:
            for pid in (runner["runner_pid"], runner["tool_pid"]):
                if process_alive(pid):
                    os.kill(pid, signal.SIGKILL)
        if worker is not None:
            await asyncio.wait_for(asyncio.shield(worker), 30)
