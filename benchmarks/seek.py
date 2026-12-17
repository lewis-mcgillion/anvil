"""Seek latency into a sealed 10k-event recording, through the playback API.

The recording is captured with the public SDK against a running API, sealed
through the API, and then read back with `GET .../runs/{run_id}/projection
?cursor=<event_id>`, the endpoint the dashboard's playback uses. Each sample is
one HTTP seek to a cursor chosen at random over the whole recording, timed from
request to parsed response; every response must land on the cursor's position.
The first sample is also reported on its own, because it reads the events from
PostgreSQL and orders them, while later ones use the API's sealed-run cache.

Sealing works the job queue in this process with the worker's `work_once`.
Run from the repository root with the server and SDK installed, against a
project seeded by web/test/e2e/seed.py:

    python benchmarks/seek.py --api http://127.0.0.1:8080/v1 --seed SEED.json \
        --database-url postgresql+asyncpg://... --environment NAME --output FILE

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
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.measurement import host, summary  # noqa: E402

TARGET_P95_MS = 250.0
EVENTS = 10_000
# The playback endpoint, relative to the /v1 API root.
PROJECTION_PATH = "/projects/{project_id}/runs/{run_id}/projection"


async def measure(client: httpx.AsyncClient, project_id: str, run_id: str, cursors: list[str],
                  seeks: int, seed: int) -> dict:
    """Time ``seeks`` seeks to random cursors; cursor ``i`` ends at position ``i + 2``."""
    rng = random.Random(seed)
    path = PROJECTION_PATH.format(project_id=project_id, run_id=run_id)
    samples, positions, event_count = [], [], None
    for _ in range(seeks):
        index = rng.randrange(len(cursors))
        started = time.perf_counter()
        response = await client.get(path, params={"cursor": cursors[index]})
        body = response.json()
        elapsed = (time.perf_counter() - started) * 1000
        if response.status_code != 200 or body.get("position") != index + 2:
            raise RuntimeError(f"seek to position {index + 2} failed: HTTP {response.status_code} "
                               f"position {body.get('position')}")
        event_count = body["event_count"]
        samples.append(elapsed)
        positions.append(index + 2)
    result = summary(samples)
    return {"event_count": event_count, "positions": positions,
            "first_seek_ms": result["samples"][0], "seek_ms": result}


async def run(api: str, seed: dict, database_url: str, events: int, seeks: int,
              random_seed: int) -> dict:
    from anvil import AnvilClient
    from anvil_server.database import engine_for

    from benchmarks.workload import CAPTURE_POLICY, record_agent_run, seal

    with AnvilClient(api, seed["capture_key"], project_id=seed["project_id"],
                     redaction=CAPTURE_POLICY) as capture:
        run_id, cursors = await asyncio.to_thread(record_agent_run, capture, events, "baseline")
    engine = engine_for(database_url)
    try:
        async with httpx.AsyncClient(base_url=api, timeout=60, headers={
                "Authorization": f"Bearer {seed['capture_key']}"}) as client:
            await seal(client, engine, seed["project_id"], run_id)
    finally:
        await engine.dispose()
    async with httpx.AsyncClient(base_url=api, timeout=60, headers={
            "Authorization": f"Bearer {seed['read_key']}"}) as client:
        result = await measure(client, seed["project_id"], run_id, cursors, seeks, random_seed)
    if result["event_count"] != events:
        raise RuntimeError(f"recording has {result['event_count']} events, not {events}")
    return {"run_id": run_id, **result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--api", required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--database-url", default=os.environ.get("ANVIL_DATABASE_URL"))
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--events", type=int, default=EVENTS)
    parser.add_argument("--seeks", type=int, default=200)
    parser.add_argument("--random-seed", type=int, default=475)
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or ANVIL_DATABASE_URL is required")
    result = asyncio.run(run(args.api, json.loads(args.seed.read_text()), args.database_url,
                             args.events, args.seeks, args.random_seed))
    met = result["seek_ms"]["p95"] < TARGET_P95_MS
    report = {"benchmark": "seek", "environment": args.environment, "unit": "ms",
              "target": {"p95_ms": TARGET_P95_MS, "events": EVENTS}, "target_met": met,
              "host": host(), "events": args.events, "seeks": args.seeks,
              "random_seed": args.random_seed, **result}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"environment": args.environment, "target_met": met,
                      "first_seek_ms": result["first_seek_ms"]} | {
        stat: result["seek_ms"][stat] for stat in ("p50", "p95", "p99", "max")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
