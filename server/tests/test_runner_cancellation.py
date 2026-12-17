"""Cancelling a running isolated session stops its runner promptly (#462).

No Docker and no PostgreSQL: the real `supervise_container` starts
stalled_runner.py where it would start `docker run`, in its own process group,
after every isolation check on the launch, the socket and the seccomp profile.
The runner holds its supervisor connection open and waits on a child process
that never finishes, as a runner does while a tool call is in flight.

The socket directory and socket are really chowned to the sandbox identity.
Production pins that identity to 65534:65534, which only root can chown to, so
these tests set it to the identity they run as. They take the same cancel path
as root or not, and never skip.
"""

import asyncio
import json
import os
import signal
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest

from anvil_server import runner_policy, runner_supervisor
from anvil_server.attempt_provenance import run_leased_attempt
from anvil_server.jobs import LeaseLost
from anvil_server.replay.fixtures import FixtureSession
from anvil_server.runner_events import run_persisted_recorded_session
from anvil_server.runner_fixtures import RecordedRunnerFixtures
from anvil_server.runner_pb2 import SupervisorMessage
from anvil_server.runner_policy import RunnerLaunch

STALLED_RUNNER = Path(__file__).resolve().parent / "stalled_runner.py"
# docs/architecture.md: runner cancellation, termination within 10 seconds.
CANCELLATION_TARGET_SECONDS = 10
# The worker's lease heartbeat runs every 10 seconds; a cancel noticed only
# there would use the whole target before the runner is even signalled.
HEARTBEAT_LEASE = timedelta(seconds=30)
WALL_TIME_SECONDS = 120
PROJECT = UUID("0199b167-0000-7000-8000-000000000011")


def process_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


@pytest.fixture
def stalled_runner(tmp_path, monkeypatch):
    """Launch the stalled runner in place of the container; yield its paths."""
    monkeypatch.setattr(runner_policy, "SANDBOX_UID", os.geteuid())
    monkeypatch.setattr(runner_policy, "SANDBOX_GID", os.getegid())
    # A Unix socket path is limited to 107 bytes, which tmp_path can exceed.
    sockets = tempfile.TemporaryDirectory(prefix="anvil-cancel-", dir="/tmp")
    root = Path(sockets.name)
    root.chmod(0o755)
    ready = tmp_path / "runner.json"
    profile = tmp_path / "seccomp.json"
    profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": []}))
    profile.chmod(0o644)
    checked = runner_policy.container_arguments

    def synthetic(launch, socket_directory, seccomp_profile):
        checked(launch, socket_directory, seccomp_profile)
        return (sys.executable, str(STALLED_RUNNER), str(socket_directory), str(ready))

    async def no_image_store(launch):
        launch.validate()

    monkeypatch.setattr(runner_policy, "container_arguments", synthetic)
    monkeypatch.setattr(runner_supervisor, "verify_local_runner_image", no_image_store)
    pids = []
    try:
        yield {"root": root, "ready": ready, "profile": profile, "pids": pids}
    finally:
        # A failing test must not leave its runner behind for the next one.
        for pid in pids:
            if process_alive(pid):
                os.kill(pid, signal.SIGKILL)
        sockets.cleanup()


def session(paths):
    launch = RunnerLaunch(image="registry.example/runner@sha256:" + "d" * 64,
                          network_disabled=True, read_only_root=True, no_new_privileges=True,
                          drop_all_capabilities=True, seccomp_enforced=True, uds_only=True,
                          image_environment_verified=True)
    return run_persisted_recorded_session(
        None, PROJECT, launch, paths["root"] / "anvil-runner-cancel", paths["profile"],
        adapter="google-adk", config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
        fixtures=RecordedRunnerFixtures(FixtureSession([])), timeout_seconds=WALL_TIME_SECONDS)


async def runner_waiting(paths, task, timeout=15):
    deadline = time.monotonic() + timeout
    while not paths["ready"].exists():
        if task.done():
            task.result()
            raise AssertionError("the session ended before the runner reached its tool wait")
        if time.monotonic() > deadline:
            raise TimeoutError("the stalled runner never reached its tool wait")
        await asyncio.sleep(0.02)
    runner = json.loads(paths["ready"].read_text())
    paths["pids"].extend((runner["runner_pid"], runner["tool_pid"]))
    return runner


async def settle(task):
    """Make sure a task that outlived its deadline ends, so the test fails rather than hangs."""
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=CANCELLATION_TARGET_SECONDS)


@pytest.mark.asyncio
async def test_cancelled_session_kills_runner_group_and_reclaims_the_socket(stalled_runner):
    task = asyncio.create_task(session(stalled_runner))
    try:
        runner = await runner_waiting(stalled_runner, task)
        socket_directory = stalled_runner["root"] / "anvil-runner-cancel"
        assert (socket_directory / "supervisor.sock").exists()
        assert socket_directory.stat().st_uid == runner_policy.SANDBOX_UID

        started = time.monotonic()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=CANCELLATION_TARGET_SECONDS)
        elapsed = time.monotonic() - started

        assert done, (f"session still running {elapsed:.1f} s after cancel: leaving the supervisor "
                      "socket server waits for the connection the runner still holds")
        assert task.cancelled()
        assert not process_alive(runner["runner_pid"])
        assert not process_alive(runner["tool_pid"])
        assert list(stalled_runner["root"].iterdir()) == []
        assert elapsed < CANCELLATION_TARGET_SECONDS
    finally:
        await settle(task)


@pytest.mark.asyncio
async def test_cancel_request_stops_running_attempt_before_heartbeat(stalled_runner):
    requested = asyncio.Event()
    sealed, completed, polled = [], [], []

    class Queue:
        """The JobQueue contract: a cancelled job fails its lease heartbeat."""
        lease_duration = HEARTBEAT_LEASE

        async def acquire_job(self, project_id, job_id, token):
            return {"id": job_id}

        async def heartbeat(self, *args):
            if requested.is_set():
                raise LeaseLost("Lease expired or does not belong to this worker")

        async def cancel_requested(self, *args):
            polled.append(time.monotonic())
            return requested.is_set()

        async def complete(self, project_id, job_id, token, status):
            completed.append(status)

    async def execute():
        await session(stalled_runner)
        return {"outcome": "succeeded"}

    async def seal(evidence):
        sealed.append(evidence)

    details = {"reexecution_id": "attempt", "recording_id": "recording", "agent_version_id": "agent",
               "image_digest": "registry.example/runner@sha256:" + "d" * 64,
               "adapter": "google-adk", "adapter_version": "0.1.0", "model_mode": "recorded",
               "fixture_policy": "strict", "seed": 0, "budgets": {"wall_seconds": WALL_TIME_SECONDS}}
    task = asyncio.create_task(run_leased_attempt(Queue(), PROJECT, PROJECT, PROJECT, details, execute, seal))
    try:
        runner = await runner_waiting(stalled_runner, task)
        started = time.monotonic()
        requested.set()
        done, _ = await asyncio.wait({task}, timeout=CANCELLATION_TARGET_SECONDS)
        elapsed = time.monotonic() - started

        assert done, f"attempt still running {elapsed:.1f} s after the cancel request"
        evidence = task.result()
        assert evidence["outcome"] == "cancelled"
        assert [entry["outcome"] for entry in sealed] == ["cancelled"]
        assert completed == ["cancelled"]
        assert not process_alive(runner["runner_pid"])
        assert not process_alive(runner["tool_pid"])
        assert list(stalled_runner["root"].iterdir()) == []
        # Well inside the target, and before the first 10-second heartbeat.
        assert elapsed < CANCELLATION_TARGET_SECONDS / 2, elapsed
        assert any(moment >= started for moment in polled)
    finally:
        await settle(task)
