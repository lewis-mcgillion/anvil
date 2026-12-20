"""Seek latency into sealed 10k-event recordings, through the playback API.

Recordings are captured with the public SDK against a running API, sealed
through the API, and then read back with `GET .../runs/{run_id}/projection
?cursor=<event_id>`, the endpoint the dashboard's playback uses. Each sample is
one HTTP seek to a cursor chosen at random over the whole recording, timed from
request to parsed response; every response must land on the cursor's position.

Two kinds of seek are timed and reported separately:

- cold: one seek into each of `--cold-seeks` distinct recordings, each right
  after `--restart-command` has restarted both the API and PostgreSQL and the
  API answers `/health/ready` again. The API's sealed-run index cache and
  PostgreSQL's shared buffers are both empty, so the seek reads the events from
  PostgreSQL and orders them. The operating system's page cache is not dropped
  by this harness; the restart command may do so where it is allowed to.
- warm: `--seeks` seeks into the last recording, after its cold seek, so every
  one is served from the API's cache.

The target is judged on the cold p95, the worst case a user meets after a
restart or deploy, or once a recording has left the cache. At least
MIN_COLD_SEEKS cold seeks are needed for that p95 to mean anything.

Sealing works the job queue in this process with the worker's `work_once`.
Run from the repository root with the server and SDK installed, against a
project seeded by web/test/e2e/seed.py:

    python benchmarks/seek.py --api http://127.0.0.1:8080/v1 --seed SEED.json \
        --database-url postgresql+asyncpg://... --restart-command 'CMD' \
        --environment NAME --output FILE

The report says whether the target was met; the exit status is nonzero only
when the benchmark itself fails.
"""

import argparse
import asyncio
import json
import os
import random
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.measurement import host, summary  # noqa: E402

TARGET_P95_MS = 250.0
EVENTS = 10_000
MIN_COLD_SEEKS = 20
READY_TIMEOUT_SECONDS = 120.0
# The playback endpoint, relative to the /v1 API root.
PROJECTION_PATH = "/projects/{project_id}/runs/{run_id}/projection"


async def _seek(client: httpx.AsyncClient, project_id: str, run_id: str, cursors: list[str],
                index: int) -> tuple[float, int]:
    """Time one seek to cursor ``index``, which must land on position ``index + 2``."""
    path = PROJECTION_PATH.format(project_id=project_id, run_id=run_id)
    started = time.perf_counter()
    response = await client.get(path, params={"cursor": cursors[index]})
    body = response.json()
    elapsed = (time.perf_counter() - started) * 1000
    if response.status_code != 200 or body.get("position") != index + 2:
        raise RuntimeError(f"seek to position {index + 2} failed: HTTP {response.status_code} "
                           f"position {body.get('position')}")
    return elapsed, body["event_count"]


async def measure(client: httpx.AsyncClient, project_id: str, run_id: str, cursors: list[str],
                  seeks: int, seed: int) -> dict:
    """Time ``seeks`` seeks to random cursors of one recording."""
    rng = random.Random(seed)
    samples, positions, event_count = [], [], None
    for _ in range(seeks):
        index = rng.randrange(len(cursors))
        elapsed, event_count = await _seek(client, project_id, run_id, cursors, index)
        samples.append(elapsed)
        positions.append(index + 2)
    return {"event_count": event_count, "positions": positions, "seek_ms": summary(samples)}


async def measure_cold(client: httpx.AsyncClient, project_id: str,
                       recordings: list[tuple[str, list[str]]],
                       restart: Callable[[], Awaitable[None]], seed: int) -> dict:
    """Restart, then time one seek into each recording; no recording is read twice."""
    run_ids = [run_id for run_id, _ in recordings]
    if len(set(run_ids)) != len(run_ids):
        raise ValueError("each cold seek needs a recording that has not been read before")
    rng = random.Random(seed)
    samples, positions, event_count = [], [], None
    for run_id, cursors in recordings:
        await restart()
        index = rng.randrange(len(cursors))
        elapsed, event_count = await _seek(client, project_id, run_id, cursors, index)
        samples.append(elapsed)
        positions.append(index + 2)
    return {"event_count": event_count, "run_ids": run_ids, "positions": positions,
            "seek_ms": summary(samples)}


def report(*, warm: dict, cold: dict | None, **fields) -> dict:
    """The report, judged on the cold p95; refused without enough cold seeks."""
    if cold is None or cold["seek_ms"]["count"] < MIN_COLD_SEEKS:
        raise ValueError(f"the target is judged on at least {MIN_COLD_SEEKS} cold seeks")
    return {"benchmark": "seek", "unit": "ms",
            "target": {"p95_ms": TARGET_P95_MS, "events": EVENTS, "judged_on": "cold"},
            "target_met": cold["seek_ms"]["p95"] < TARGET_P95_MS,
            "warm": warm, "cold": cold, **fields}


async def restarter(client: httpx.AsyncClient, command: str) -> Callable[[], Awaitable[None]]:
    async def restart() -> None:
        process = await asyncio.create_subprocess_shell(command)
        if await process.wait() != 0:
            raise RuntimeError(f"restart command exited {process.returncode}")
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while True:
            try:
                if (await client.get("/health/ready")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("the API did not become ready after a restart")
            await asyncio.sleep(0.2)

    return restart


async def run(api: str, seed: dict, database_url: str, events: int, seeks: int, cold_seeks: int,
              restart_command: str, random_seed: int) -> dict:
    from anvil import AnvilClient
    from anvil_server.database import engine_for, worker_database_limits

    from benchmarks.workload import CAPTURE_POLICY, record_agent_run, seal

    recordings = []
    # The engine works the seal jobs the way the worker process does, so it uses the worker's limits.
    engine = engine_for(database_url, worker_database_limits())
    try:
        async with httpx.AsyncClient(base_url=api, timeout=60, headers={
                "Authorization": f"Bearer {seed['capture_key']}"}) as client:
            with AnvilClient(api, seed["capture_key"], project_id=seed["project_id"],
                             redaction=CAPTURE_POLICY) as capture:
                for _ in range(cold_seeks):
                    run_id, cursors = await asyncio.to_thread(record_agent_run, capture, events,
                                                              "baseline")
                    await seal(client, engine, seed["project_id"], run_id)
                    recordings.append((run_id, cursors))
    finally:
        await engine.dispose()
    async with httpx.AsyncClient(base_url=api, timeout=60, headers={
            "Authorization": f"Bearer {seed['read_key']}"}) as client:
        restart = await restarter(client, restart_command)
        cold = await measure_cold(client, seed["project_id"], recordings, restart, random_seed)
        run_id, cursors = recordings[-1]
        warm = await measure(client, seed["project_id"], run_id, cursors, seeks, random_seed)
        warm["run_id"] = run_id
    for result in (cold, warm):
        if result["event_count"] != events:
            raise RuntimeError(f"recording has {result['event_count']} events, not {events}")
    return {"warm": warm, "cold": cold}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--api", required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--database-url", default=os.environ.get("ANVIL_DATABASE_URL"))
    parser.add_argument("--restart-command", required=True,
                        help="shell command that restarts the API and PostgreSQL")
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--events", type=int, default=EVENTS)
    parser.add_argument("--seeks", type=int, default=200)
    parser.add_argument("--cold-seeks", type=int, default=30)
    parser.add_argument("--random-seed", type=int, default=475)
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or ANVIL_DATABASE_URL is required")
    if args.cold_seeks < MIN_COLD_SEEKS:
        parser.error(f"--cold-seeks must be at least {MIN_COLD_SEEKS}")
    result = asyncio.run(run(args.api, json.loads(args.seed.read_text()), args.database_url,
                             args.events, args.seeks, args.cold_seeks, args.restart_command,
                             args.random_seed))
    output = report(**result, environment=args.environment, host=host(), events=args.events,
                    seeks=args.seeks, cold_seeks=args.cold_seeks, random_seed=args.random_seed,
                    restart_command=args.restart_command)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"environment": args.environment, "target_met": output["target_met"]} | {
        f"{kind}_{stat}": result[kind]["seek_ms"][stat]
        for kind in ("cold", "warm") for stat in ("p50", "p95", "p99", "max")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
