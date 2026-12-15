"""Failure injections and evidence records for the drills in docs/failure-drills.md.

Each executed drill has one injector here, named in
scripts/verify_failure_drills.py, which accepts an inventory entry only if the
test it names calls that drill's injector. A test that never causes the
failure cannot stand in for the drill.

`drill()` times a drill and, when ANVIL_DRILL_EVIDENCE_DIR is set, writes its
inventory entry, with the test's own observations, to `<dir>/<drill>.json`.
"""

import json
import os
import platform
import resource
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY))
from benchmarks.ingest import sustained_phase  # noqa: E402


def kill_worker(process: subprocess.Popen) -> int:
    """worker_crash: SIGKILL a worker process, so nothing in it can clean up."""
    process.send_signal(signal.SIGKILL)
    return process.wait(timeout=10)


def stop_database() -> None:
    """database_outage: stop PostgreSQL with the operator-supplied command."""
    subprocess.run(os.environ["ANVIL_DRILL_DATABASE_STOP"], shell=True, check=True)


def start_database() -> None:
    subprocess.run(os.environ["ANVIL_DRILL_DATABASE_START"], shell=True, check=True)


async def drive_capture_load(client, project_id: str, rate: int, seconds: int, lanes: int) -> dict:
    """high_load: send paced 100-event batches from more lanes than the server
    admits at once, honouring every 429 Retry-After until each batch lands."""
    return await sustained_phase(client, project_id, rate, seconds, lanes, os.getpid())


def _live_children() -> int:
    parent = str(os.getpid())
    count = 0
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        # fields[0] is the state and fields[1] the parent PID; zombies are reaped.
        count += fields[1] == parent and fields[0] != "Z"
    return count


def _peak_memory_bytes() -> int:
    own = next(int(line.split()[1]) * 1024 for line in Path("/proc/self/status").read_text().splitlines()
               if line.startswith("VmHWM:"))
    return max(own, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024)


@contextmanager
def drill(name: str, node):
    """Yield a dict for observations; record the drill as passed only if the body returns.

    `node` is the pytest item running the drill (`request.node`).
    """
    test = f"{Path(node.path).resolve().relative_to(REPOSITORY)}::{node.originalname}"
    observations: dict = {}
    started = time.monotonic()
    passed = False
    try:
        yield observations
        passed = True
    finally:
        directory = os.environ.get("ANVIL_DRILL_EVIDENCE_DIR")
        if directory:
            revision = os.environ.get("GITHUB_SHA") or subprocess.run(
                ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPOSITORY).stdout.strip()
            cpu = next((line.split(":", 1)[1].strip() for line in
                        Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name")), "")
            record = {"drill": name, "test": test, "passed": passed, "revision": revision,
                      "platform": f"{platform.platform()}; {cpu}; {os.cpu_count()} CPUs",
                      "evidence_path": f"docs/release/drills/{name}.json",
                      "orphan_runners": _live_children(), "peak_memory_bytes": _peak_memory_bytes(),
                      "duration_seconds": round(time.monotonic() - started, 3),
                      "observations": observations}
            Path(directory).mkdir(parents=True, exist_ok=True)
            (Path(directory) / f"{name}.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
