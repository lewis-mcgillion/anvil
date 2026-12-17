"""Ingest latency and sustained throughput against a running API and PostgreSQL.

Two phases, both over HTTP with 2 KiB `model.chunk` events in 100-event batches:

- latency: one client posts batches back to back and times each request;
- sustained: batches are due on a fixed schedule at the target event rate and
  spread over parallel lanes, one run per lane. A batch's latency counts from
  when it was due, so a server that falls behind cannot hide it by slowing the
  client down.

A lane that falls a minute behind schedule stops, and the report says when.
A lane opens a new run before it reaches the 64 MiB per-run capture limit.
The unsealed-byte quota (`ANVIL_CAPTURE_MAX_OPEN_BYTES`, 1 GiB by default) must
be raised on the server for runs longer than about eight minutes, because
nothing is sealed. Run from the repository root:

    python benchmarks/ingest.py --api http://127.0.0.1:8080/v1 --seed SEED.json \
        --environment NAME --output FILE [--server-pid PID]

SEED.json holds `project_id` and `capture_key`, as printed by web/test/e2e/seed.py.
The report says which targets were met; the exit status is nonzero only when
the benchmark itself fails.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
from anvil._types import timestamp, uuid7

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.measurement import host, summary  # noqa: E402

TARGETS = {"batch_p95_ms": 250.0, "events_per_second": 1000, "sustained_seconds": 1800}
BATCH_EVENTS = 100
EVENT_BYTES = 2048
MAX_LAG_SECONDS = 60  # A lane this far behind schedule stops: the rate is not sustainable.
RUN_EVENTS = 25_000  # 25,000 2 KiB events stay well under the 64 MiB run limit.
# Words, not one repeated character: the server's credential scrubber runs eight
# regular expressions over every string, and their cost depends on the text.
PROSE = ("the agent asked the search tool for recent results and the model returned "
         "a summary of each source with a brief quote and a link ") * 20


class Lane:
    """One run that receives batches in sequence order."""

    def __init__(self, client: httpx.AsyncClient, project_id: str):
        self.client, self.project_id = client, project_id
        self.run_id = self.stream_id = None
        self.sequence = RUN_EVENTS
        self.runs = 0

    async def open(self) -> None:
        response = await self.client.post(
            f"/projects/{self.project_id}/runs", headers={"Idempotency-Key": uuid7()},
            json={"agent_name": "ingest-benchmark", "adapter": "benchmark", "adapter_version": "1"})
        response.raise_for_status()
        created = response.json()
        self.run_id, self.stream_id, self.sequence = created["id"], created["stream_id"], 0
        self.runs += 1

    async def batch(self) -> bytes:
        if self.sequence + BATCH_EVENTS > RUN_EVENTS:
            await self.open()
        events = [event(self.run_id, self.stream_id, self.sequence + index) for index in range(BATCH_EVENTS)]
        self.sequence += BATCH_EVENTS
        return json.dumps({"events": events}, separators=(",", ":")).encode()

    async def send(self, body: bytes, outcome: dict) -> None:
        """Post one batch, honouring 429 Retry-After until it is accepted."""
        while True:
            response = await self.client.post(
                f"/projects/{self.project_id}/runs/{self.run_id}/events:batch", content=body,
                headers={"Content-Type": "application/json"})
            if response.status_code == 429:
                retry_after = int(response.headers["Retry-After"])
                outcome["throttled"] += 1
                counts = outcome["retry_after_seconds"]
                counts[str(retry_after)] = counts.get(str(retry_after), 0) + 1
                await asyncio.sleep(retry_after)
                continue
            if response.status_code != 200 or response.json()["accepted"] != BATCH_EVENTS:
                raise RuntimeError(f"batch rejected: HTTP {response.status_code} {response.text[:200]}")
            outcome["accepted"] += BATCH_EVENTS
            return


def event(run_id: str, stream_id: str, sequence: int) -> dict:
    value = {"schema_version": "1", "event_id": uuid7(), "run_id": run_id, "stream_id": stream_id,
             "sequence": sequence, "type": "model.chunk", "occurred_at": timestamp(),
             "parent_event_ids": [], "payload": {"chunk_index": sequence, "chunk": {"text": ""}}}
    padding = EVENT_BYTES - len(json.dumps(value, separators=(",", ":")))
    value["payload"]["chunk"]["text"] = PROSE[:padding]
    return value


def resident_bytes(pid: int | None) -> int | None:
    if pid is None:
        return None
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


async def latency_phase(client: httpx.AsyncClient, project_id: str, batches: int) -> dict:
    lane = Lane(client, project_id)
    outcome = {"accepted": 0, "throttled": 0, "retry_after_seconds": {}}
    samples = []
    for _ in range(batches):
        body = await lane.batch()
        started = time.perf_counter()
        await lane.send(body, outcome)
        samples.append((time.perf_counter() - started) * 1000)
    return {"batches": batches, "events_per_batch": BATCH_EVENTS, "event_bytes": EVENT_BYTES,
            "runs": lane.runs, **outcome, "latency_ms": summary(samples)}


async def sustained_phase(client: httpx.AsyncClient, project_id: str, rate: int, seconds: int,
                          lanes: int, server_pid: int | None) -> dict:
    interval = BATCH_EVENTS / rate
    total = int(seconds * rate / BATCH_EVENTS)
    outcome = {"accepted": 0, "throttled": 0, "retry_after_seconds": {}}
    latency, service, lateness = [], [], []
    accepted_at = []
    memory = []
    workers = [Lane(client, project_id) for _ in range(lanes)]
    for lane in workers:
        await lane.open()
    start = time.perf_counter() + 0.5
    behind = []

    async def drive(index: int) -> None:
        lane = workers[index]
        for batch in range(index, total, lanes):
            due = start + batch * interval
            delay = due - time.perf_counter()
            if delay < -MAX_LAG_SECONDS:
                behind.append(round(due - start, 1))
                return
            body = await lane.batch()
            delay = due - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            sent = time.perf_counter()
            await lane.send(body, outcome)
            done = time.perf_counter()
            latency.append((done - due) * 1000)
            service.append((done - sent) * 1000)
            lateness.append(max(0.0, sent - due) * 1000)
            accepted_at.append(done - start)

    async def sample_memory() -> None:
        while True:
            memory.append(resident_bytes(server_pid))
            await asyncio.sleep(1)

    sampler = asyncio.create_task(sample_memory())
    try:
        await asyncio.gather(*(drive(index) for index in range(lanes)))
    finally:
        sampler.cancel()
    elapsed = max(accepted_at)
    per_second = [0] * (int(elapsed) + 1)
    for moment in accepted_at:
        per_second[int(moment)] += BATCH_EVENTS
    achieved = outcome["accepted"] / elapsed
    rss = [value for value in memory if value is not None]
    return {"target_events_per_second": rate, "scheduled_seconds": seconds, "lanes": lanes,
            "runs": sum(lane.runs for lane in workers), "batches": total,
            "events_per_batch": BATCH_EVENTS, "event_bytes": EVENT_BYTES, **outcome,
            "stopped_behind_schedule_at_seconds": min(behind) if behind else None,
            "elapsed_seconds": round(elapsed, 3), "achieved_events_per_second": round(achieved, 1),
            "accepted_events_per_second_window": per_second,
            "latency_from_due_ms": summary(latency), "service_ms": summary(service),
            "send_lateness_ms": summary(lateness),
            "server_rss_bytes": {"samples": rss, "max": max(rss)} if rss else None}


async def measure(api: str, seed: dict, batches: int, rate: int, seconds: int, lanes: int,
                  server_pid: int | None) -> dict:
    headers = {"Authorization": f"Bearer {seed['capture_key']}"}
    limits = httpx.Limits(max_connections=lanes + 1)
    async with httpx.AsyncClient(base_url=api, headers=headers, limits=limits, timeout=60) as client:
        latency = await latency_phase(client, seed["project_id"], batches)
        sustained = await sustained_phase(client, seed["project_id"], rate, seconds, lanes, server_pid)
    return {"latency": latency, "sustained": sustained}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--api", required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batches", type=int, default=500)
    parser.add_argument("--rate", type=int, default=TARGETS["events_per_second"])
    parser.add_argument("--seconds", type=int, default=TARGETS["sustained_seconds"])
    parser.add_argument("--lanes", type=int, default=8)
    parser.add_argument("--server-pid", type=int)
    args = parser.parse_args()
    results = asyncio.run(measure(args.api, json.loads(args.seed.read_text()), args.batches,
                                  args.rate, args.seconds, args.lanes, args.server_pid))
    sustained = results["sustained"]
    met = {"batch_p95": results["latency"]["latency_ms"]["p95"] < TARGETS["batch_p95_ms"],
           "sustained_rate": (sustained["scheduled_seconds"] >= TARGETS["sustained_seconds"]
                              and sustained["stopped_behind_schedule_at_seconds"] is None
                              and sustained["achieved_events_per_second"] >= 0.99 * TARGETS["events_per_second"])}
    report = {"benchmark": "ingest", "environment": args.environment, "targets": TARGETS,
              "targets_met": met, "host": host(),
              "server_settings": {key: os.environ.get(key) for key in (
                  "ANVIL_CAPTURE_MAX_OPEN_BYTES", "ANVIL_CAPTURE_MAX_IN_FLIGHT")},
              **results}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"environment": args.environment, "targets_met": met,
                      "batch_latency_ms": {stat: results["latency"]["latency_ms"][stat]
                                           for stat in ("p50", "p95", "p99", "max")},
                      "achieved_events_per_second": sustained["achieved_events_per_second"],
                      "throttled": sustained["throttled"],
                      "latency_from_due_ms": {stat: sustained["latency_from_due_ms"][stat]
                                              for stat in ("p50", "p95", "p99", "max")}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
