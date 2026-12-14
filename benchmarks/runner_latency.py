"""Isolated runner startup and cancellation latency, measured with real containers.

Each sample launches the runner image through the production launcher
(`supervise_container`, with every isolation flag and the seccomp profile):

- startup: from launching `docker run` to receiving the runner's `RunnerHello`
  on the supervisor socket (the image must already be local);
- cancellation: from cancelling the supervising task to that task returning
  with the container removed.

Run as root from the repository root, with the runner image pinned by digest:

    python benchmarks/runner_latency.py --image IMAGE@sha256:... \
        --seccomp deploy/containers/runner-seccomp.json --environment NAME --output FILE
"""

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from anvil_server.runner_policy import (RunnerLaunch, prepare_runner_socket_directory,
                                        supervise_container, verify_local_runner_image)
from anvil_server.runner_supervisor import read_runner_message

TARGETS = {"startup_p95_seconds": 5.0, "cancellation_max_seconds": 10.0}


def containers() -> set[str]:
    return set(subprocess.run(["docker", "ps", "-aq", "--no-trunc"], capture_output=True,
                              text=True, check=True).stdout.split())


async def sample(launch: RunnerLaunch, seccomp: Path) -> tuple[float, float]:
    """Return (startup, cancellation) seconds for one container."""
    before = containers()
    root = Path(tempfile.mkdtemp(prefix="anvil-bench-"))
    directory = root / "uds"
    prepare_runner_socket_directory(directory)
    socket_path = directory / "supervisor.sock"
    hello = asyncio.get_running_loop().create_future()

    async def accept(reader, writer):
        message = await read_runner_message(reader)
        if not hello.done():
            hello.set_result((time.perf_counter(), message.WhichOneof("message")))
        await reader.read()  # Hold the runner until it is killed.
        writer.close()

    server = await asyncio.start_unix_server(accept, path=str(socket_path))
    os.chown(socket_path, 65534, 65534)
    socket_path.chmod(0o600)
    try:
        started = time.perf_counter()
        container = asyncio.create_task(supervise_container(launch, directory, seccomp,
                                                            timeout_seconds=60))
        done, _ = await asyncio.wait({hello, container}, timeout=60,
                                     return_when=asyncio.FIRST_COMPLETED)
        if hello not in done:
            container.cancel()
            await asyncio.gather(container, return_exceptions=True)
            raise RuntimeError("runner exited or timed out before RunnerHello")
        said_hello, kind = hello.result()
        if kind != "hello":
            raise RuntimeError(f"runner sent {kind} before RunnerHello")
        cancelled = time.perf_counter()
        container.cancel()
        await asyncio.gather(container, return_exceptions=True)
        gone = time.perf_counter()
        if containers() - before:
            raise RuntimeError("cancelled runner container was not removed")
        return said_hello - started, gone - cancelled
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)
        directory.rmdir()
        root.rmdir()


def summary(samples: list[float]) -> dict:
    return {"count": len(samples), "samples": [round(value, 4) for value in samples],
            "p50": round(statistics.median(samples), 4),
            "p95": round(statistics.quantiles(samples, n=20, method="inclusive")[18], 4),
            "max": round(max(samples), 4)}


def host() -> dict:
    info = json.loads(subprocess.run(["docker", "info", "--format", "{{json .}}"],
                                     capture_output=True, text=True, check=True).stdout)
    cpu = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")), platform.processor())
    return {"uname": " ".join(platform.uname()), "cpu": cpu, "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
            "docker": {key: info.get(key) for key in (
                "ServerVersion", "OperatingSystem", "KernelVersion", "NCPU", "MemTotal",
                "Driver", "DefaultRuntime", "CgroupVersion", "SecurityOptions")}}


async def measure(image: str, seccomp: Path, runs: int) -> dict:
    launch = RunnerLaunch(image=image, network_disabled=True, read_only_root=True,
                          no_new_privileges=True, drop_all_capabilities=True,
                          seccomp_enforced=True, uds_only=True, image_environment_verified=True)
    await verify_local_runner_image(launch)
    startup, cancellation = [], []
    for _ in range(runs):
        started, stopped = await sample(launch, seccomp)
        startup.append(started)
        cancellation.append(stopped)
    return {"startup_seconds": summary(startup), "cancellation_seconds": summary(cancellation)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--seccomp", type=Path, required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=50)
    args = parser.parse_args()
    results = asyncio.run(measure(args.image, args.seccomp.resolve(), args.runs))
    met = (results["startup_seconds"]["p95"] < TARGETS["startup_p95_seconds"]
           and results["cancellation_seconds"]["max"] < TARGETS["cancellation_max_seconds"])
    report = {"environment": args.environment,
              "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "image": args.image, "targets": TARGETS, "targets_met": met, "host": host(),
              **results}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({key: report[key] for key in ("environment", "targets_met")} | {
        name: {stat: results[name][stat] for stat in ("p50", "p95", "max")} for name in results}))
    return 0 if met else 1


if __name__ == "__main__":
    sys.exit(main())
