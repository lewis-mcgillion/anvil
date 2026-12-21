"""Failure injections and evidence records for the drills in docs/failure-drills.md.

Each drill has one injector here, named in scripts/verify_failure_drills.py,
which accepts an inventory entry only if the test it names calls that drill's
injector. A test that never causes the failure cannot stand in for the drill.

`drill()` times a drill and, when ANVIL_DRILL_EVIDENCE_DIR is set, writes its
inventory entry, with the test's own observations and the host it ran on, to
`<dir>/<drill>.json`.
"""

import asyncio
import json
import os
import platform
import re
import resource
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
from sqlalchemy import text

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY))
from benchmarks.ingest import sustained_phase  # noqa: E402


def kill_worker(process: subprocess.Popen) -> int:
    """worker_crash: SIGKILL a worker process, so nothing in it can clean up."""
    process.send_signal(signal.SIGKILL)
    return process.wait(timeout=10)


def database_commands() -> tuple[str, str] | None:
    """The operator's (stop, start) commands for PostgreSQL, or None unless both are set.

    The outage drill runs only with both: a stop command without a start
    command would stop the database and leave it down.
    """
    stop = os.environ.get("ANVIL_DRILL_DATABASE_STOP")
    start = os.environ.get("ANVIL_DRILL_DATABASE_START")
    return (stop, start) if stop and start else None


def stop_database() -> None:
    """database_outage: stop PostgreSQL with the operator-supplied command."""
    subprocess.run(database_commands()[0], shell=True, check=True)


def start_database() -> None:
    subprocess.run(database_commands()[1], shell=True, check=True)


async def drive_capture_load(client, project_id: str, rate: int, seconds: int, lanes: int) -> dict:
    """high_load: send paced 100-event batches from more lanes than the server
    admits at once, honouring every 429 Retry-After until each batch lands."""
    return await sustained_phase(client, project_id, rate, seconds, lanes, os.getpid())


# disk_full ---------------------------------------------------------------

CAPPED_TABLESPACE = "anvil_drill_capped"
FILLER = "anvil_drill_disk_filler"


def _asyncpg_url(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def fill_disk(admin_url: str, directory: str) -> dict:
    """disk_full: put every table and index of the database on a capped volume, then fill it.

    `directory` is an empty directory on a small filesystem the operator
    mounted for the drill and gave to the PostgreSQL server's user; `admin_url`
    is a superuser connection, needed to create a tablespace. Filler rows are
    written until PostgreSQL itself reports SQLSTATE 53100 (disk full), so the
    volume is full by the server's own account, not by a guess. WAL and the
    system catalogs stay where they were: this fills the volume that holds
    Anvil's data, not the one that holds the write-ahead log.
    """
    connection = await asyncpg.connect(_asyncpg_url(admin_url))
    try:
        await connection.execute(f"CREATE TABLESPACE {CAPPED_TABLESPACE} LOCATION '{directory}'")
        await connection.execute(f"ALTER TABLE ALL IN TABLESPACE pg_default SET TABLESPACE {CAPPED_TABLESPACE}")
        await connection.execute(f"ALTER INDEX ALL IN TABLESPACE pg_default SET TABLESPACE {CAPPED_TABLESPACE}")
        await connection.execute(f"""
            CREATE TABLE {FILLER} (pad text) WITH (autovacuum_enabled = false)
              TABLESPACE {CAPPED_TABLESPACE}""")
        await connection.execute(f"ALTER TABLE {FILLER} ALTER COLUMN pad SET STORAGE PLAIN")
        rows, error = 1000, None
        while rows:
            try:
                # md5 hex of random values does not compress, so each row takes its full size.
                await connection.execute(f"""
                    INSERT INTO {FILLER}
                    SELECT string_agg(md5(random()::text), '') FROM generate_series(1, 50), generate_series(1, $1) AS row_number
                    GROUP BY row_number""", rows)
            except asyncpg.exceptions.DiskFullError as full:
                error, rows = full, rows // 10
        if error is None:
            raise RuntimeError("the capped volume never filled")
        return {"tablespace_directory": directory, "volume": capped_volume(directory),
                "sqlstate": error.sqlstate,
                "error": str(error).split(":")[0],
                "filler_bytes": await connection.fetchval(f"SELECT pg_total_relation_size('{FILLER}')")}
    finally:
        await connection.close()


def capped_volume(directory: str) -> dict:
    """The filesystem holding `directory`: its mount point, type and size, read from the host."""
    path = Path(directory).resolve()
    mounts = [line.split()[1:3] for line in Path("/proc/mounts").read_text().splitlines()]
    mount, kind = max(((point, kind) for point, kind in mounts
                       if path == Path(point) or Path(point) in path.parents), key=lambda found: len(found[0]))
    stats = os.statvfs(path)
    return {"mount_point": mount, "filesystem": kind, "size_bytes": stats.f_blocks * stats.f_frsize}


async def free_disk(admin_url: str) -> None:
    """Release the filler, leaving Anvil's tables on the capped volume."""
    connection = await asyncpg.connect(_asyncpg_url(admin_url))
    try:
        await connection.execute(f"DROP TABLE IF EXISTS {FILLER}")
    finally:
        await connection.close()


async def restore_disk(admin_url: str) -> None:
    """Move everything back to the default tablespace and drop the capped one."""
    await free_disk(admin_url)
    connection = await asyncpg.connect(_asyncpg_url(admin_url))
    try:
        exists = await connection.fetchval(
            "SELECT count(*) FROM pg_tablespace WHERE spcname = $1", CAPPED_TABLESPACE)
        if exists:
            await connection.execute(f"ALTER TABLE ALL IN TABLESPACE {CAPPED_TABLESPACE} SET TABLESPACE pg_default")
            await connection.execute(f"ALTER INDEX ALL IN TABLESPACE {CAPPED_TABLESPACE} SET TABLESPACE pg_default")
            await connection.execute(f"DROP TABLESPACE {CAPPED_TABLESPACE}")
    finally:
        await connection.close()


# broker_outage -----------------------------------------------------------

def refuse_provider(monkeypatch, addresses=("203.0.113.10", "203.0.113.11")) -> list:
    """broker_outage: every connection the broker opens to a model provider is refused.

    The provider hostname resolves to `addresses` (no DNS is used), and each
    connection the broker then opens is sent to a local port nothing listens
    on, so the kernel refuses it. Returns the list of (address, port) the
    broker tried, so a test can see whether it fell back to another address.
    """
    import socket

    from anvil_server import broker_policy

    attempts = []
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        refused_port = closed.getsockname()[1]
    real_open_connection = asyncio.open_connection

    async def resolve(endpoint):
        return tuple(addresses)

    async def refused(host, port, **kwargs):
        attempts.append((host, port))
        return await real_open_connection("127.0.0.1", refused_port)

    monkeypatch.setattr(broker_policy, "resolve_public_endpoint", resolve)
    monkeypatch.setattr(broker_policy.asyncio, "open_connection", refused)
    return attempts


# cancellation ------------------------------------------------------------

async def cancel_runner(client, project_id, job_id, headers) -> dict:
    """cancellation: cancel the job whose runner is running, through the public API."""
    response = await client.post(f"/projects/{project_id}/jobs/{job_id}:cancel", headers=headers)
    return {"status": response.status_code, "body": response.json()}


def process_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


# evidence ----------------------------------------------------------------

async def postgres_version(engine) -> str:
    async with engine.connect() as connection:
        return (await connection.execute(text("SHOW server_version"))).scalar_one()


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


def _first(path: str, prefix: str, separator: str = ":") -> str | None:
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return None
    return next((line.split(separator, 1)[1].strip().strip('"') for line in lines
                 if line.startswith(prefix)), None)


# The settings a drill reads from the environment, recorded with each drill.
SETTINGS = ("PYTHONPATH", "ANVIL_TEST_DATABASE_URL",
            "ANVIL_DRILL_DATABASE_STOP", "ANVIL_DRILL_DATABASE_START",
            "ANVIL_DRILL_ADMIN_DATABASE_URL", "ANVIL_DRILL_CAPPED_DIRECTORY")


def _command() -> str:
    """The command line of the pytest process running the drill, from its own arguments."""
    arguments = list(sys.argv)
    if arguments and Path(arguments[0]).name == "__main__.py" and Path(arguments[0]).parent.name == "pytest":
        arguments[:1] = [sys.executable, "-m", "pytest"]
    return shlex.join(arguments)


# A password in URL user info (scheme://user:secret@host), and any password,
# secret or token given as name=value: a libpq DSN keyword, a URL query
# parameter or an environment assignment such as PGPASSWORD=... . The user
# info is masked in two passes around the keywords (#540): first to the first
# @, so a keyword later in the same token keeps its own name and is masked
# whole; then, once keyword values are masked, to the last @ in the
# blank-delimited token, so p@ss and Zx9+/Kq2w== are masked whole.
_URL_PASSWORD_TO_FIRST_AT = re.compile(r"(://[^\s:/@]*:)[^\s@]*@")
_URL_PASSWORD_TO_LAST_AT = re.compile(r"(://[^\s:/@]*:)\S*@")
_KEYWORD_PASSWORD = re.compile(
    r"(?i)((?:^|[\s?&;'\"])[a-z_]*(?:password|passwd|pwd|secret|token)=)"
    r"('[^']*'|\"[^\"]*\"|[^\s&;'\"]*)")


def _redact(value: str) -> str:
    """Mask every password form a drill setting can carry; never raise."""
    value = _URL_PASSWORD_TO_FIRST_AT.sub(r"\1***@", value)
    value = _KEYWORD_PASSWORD.sub(r"\1***", value)
    return _URL_PASSWORD_TO_LAST_AT.sub(r"\1***@", value)


def _settings() -> dict:
    return {name: _redact(value) for name in SETTINGS
            if (value := os.environ.get(name)) is not None}


def environment() -> dict:
    """The host a drill ran on and the command and settings it ran with, read from the run itself."""
    return {"cpu": _first("/proc/cpuinfo", "model name") or platform.processor(),
            "cpu_count": os.cpu_count(), "memory": _first("/proc/meminfo", "MemTotal"),
            "kernel": platform.release(), "os": _first("/etc/os-release", "PRETTY_NAME=", "="),
            "python": sys.version.split()[0],
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "user": f"uid={os.geteuid()}", "command": _command(), "settings": _settings()}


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
            host = environment()
            record = {"drill": name, "test": test, "passed": passed, "revision": revision,
                      "platform": f"{platform.platform()}; {host['cpu']}; {host['cpu_count']} CPUs",
                      "environment": host,
                      "evidence_path": f"docs/release/drills/{name}.json",
                      "orphan_runners": _live_children(), "peak_memory_bytes": _peak_memory_bytes(),
                      "duration_seconds": round(time.monotonic() - started, 3),
                      "observations": observations}
            Path(directory).mkdir(parents=True, exist_ok=True)
            (Path(directory) / f"{name}.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
