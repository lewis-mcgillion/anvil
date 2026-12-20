"""Wall time to compare two sealed 10k-event runs, through the comparison job.

A baseline and a candidate run are captured with the public SDK against a
running API and sealed through the API. The candidate returns a different tool
result on every tenth turn, so the comparison has findings to classify and
store. Each sample queues a comparison with `create_comparison` and times
`process_comparison`, the function the worker runs for a `comparison` job:
reading both runs from PostgreSQL, aligning and comparing them, and storing the
report and every finding. Waiting in the queue for a worker to poll is not
included. No worker may serve the project while this runs, or it could take
the job first; sealing works the queue in this process instead.

Run from the repository root with the server and SDK installed, against a
project seeded by web/test/e2e/seed.py:

    python benchmarks/comparison.py --api http://127.0.0.1:8080/v1 --seed SEED.json \
        --database-url postgresql+asyncpg://... --environment NAME --output FILE

The report says whether the target was met; the exit status is nonzero only
when the benchmark itself fails.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from uuid import UUID

import httpx
from anvil_server import comparisons

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.measurement import host, summary  # noqa: E402

TARGET_SECONDS = 5.0
EVENTS = 10_000


async def _divergences(engine, project_id, comparison_id) -> int:
    count, after = 0, None
    while True:
        page, after = await comparisons.list_divergences(
            engine, project_id, comparison_id, after_ordinal=after, limit=1000)
        count += len(page)
        if after is None:
            return count


async def measure(engine, project_id, baseline_recording_id, candidate_run_id, repeats: int) -> dict:
    """Queue and process ``repeats`` comparisons, timing each processing."""
    samples, results = [], []
    for _ in range(repeats):
        queued = await comparisons.create_comparison(
            engine, project_id, baseline_recording_id=baseline_recording_id,
            candidate_run_id=candidate_run_id)
        started = time.perf_counter()
        processed = await comparisons.process_comparison(engine, project_id, queued["job_id"])
        elapsed = time.perf_counter() - started
        if not processed:
            raise RuntimeError(f"comparison job {queued['job_id']} was not processed")
        outcome = await comparisons.get_comparison(engine, project_id, queued["comparison_id"])
        if outcome is None or outcome["status"] != "succeeded" or outcome["infrastructure"] != "ok":
            raise RuntimeError(f"comparison did not succeed: {outcome}")
        samples.append(elapsed)
        results.append({"comparison_id": str(queued["comparison_id"]),
                        "deterministic": outcome["deterministic"],
                        "alignment_confidence": outcome["alignment_confidence"],
                        "divergences": await _divergences(engine, project_id, queued["comparison_id"])})
    return {"wall_seconds": summary(samples), "comparisons": results}


async def run(api: str, seed: dict, database_url: str, events: int, repeats: int) -> dict:
    from anvil import AnvilClient
    from anvil_server.database import engine_for, project_connection, worker_database_limits
    from sqlalchemy import text

    from benchmarks.workload import CAPTURE_POLICY, record_agent_run, seal

    project_id = UUID(seed["project_id"])
    runs = {}
    for variant in ("baseline", "candidate"):
        with AnvilClient(api, seed["capture_key"], project_id=seed["project_id"],
                         redaction=CAPTURE_POLICY) as capture:
            runs[variant], _ = await asyncio.to_thread(record_agent_run, capture, events, variant)
    # Times the worker's job, so it runs under the worker's database limits.
    engine = engine_for(database_url, worker_database_limits())
    try:
        async with httpx.AsyncClient(base_url=api, timeout=60, headers={
                "Authorization": f"Bearer {seed['capture_key']}"}) as client:
            for run_id in runs.values():
                await seal(client, engine, seed["project_id"], run_id)
        async with project_connection(engine, project_id) as connection:
            recording = (await connection.execute(text("""
                SELECT id FROM recordings WHERE project_id = :project AND run_id = :run
            """), {"project": project_id, "run": UUID(runs["baseline"])})).scalar_one()
            counts = dict((await connection.execute(text("""
                SELECT run_id::text, count(*) FROM events
                WHERE project_id = :project AND run_id = ANY(:runs) GROUP BY run_id
            """), {"project": project_id, "runs": [UUID(value) for value in runs.values()]})).all())
        if sorted(counts.values()) != [events, events]:
            raise RuntimeError(f"stored event counts {counts} are not {events} each")
        result = await measure(engine, project_id, recording, UUID(runs["candidate"]), repeats)
    finally:
        await engine.dispose()
    return {"baseline_run_id": runs["baseline"], "baseline_recording_id": str(recording),
            "candidate_run_id": runs["candidate"], **result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--api", required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--database-url", default=os.environ.get("ANVIL_DATABASE_URL"))
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--events", type=int, default=EVENTS)
    parser.add_argument("--repeats", type=int, default=10)
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or ANVIL_DATABASE_URL is required")
    result = asyncio.run(run(args.api, json.loads(args.seed.read_text()), args.database_url,
                             args.events, args.repeats))
    wall = result["wall_seconds"]
    met = wall["max"] < TARGET_SECONDS
    report = {"benchmark": "comparison", "environment": args.environment, "unit": "s",
              "target": {"seconds": TARGET_SECONDS, "events_per_run": EVENTS}, "target_met": met,
              "host": host(), "events_per_run": args.events, "repeats": args.repeats, **result}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"environment": args.environment, "target_met": met,
                      "divergences": result["comparisons"][0]["divergences"]} | {
        stat: wall[stat] for stat in ("p50", "p95", "max")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
