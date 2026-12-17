"""SDK hot path: time one capture call in the agent's thread, network excluded.

Each sample is one public SDK call (redaction, schema validation, encoding and
admission to the exporter queue) on an active run. The exporter thread runs as
in production and drains batches to an in-process transport that acknowledges
at once, so the samples include its competition for the GIL but no network.
Run from the repository root with the SDK installed:

    python benchmarks/sdk_hot_path.py --environment NAME --output FILE

The report says whether the target was met; the exit status is nonzero only
when the benchmark itself fails, such as when capture drops an event.
"""

import argparse
import json
import sys
import time
from pathlib import Path

from anvil import AnvilClient, Response
from anvil._types import uuid7

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmarks.measurement import host, summary  # noqa: E402

TARGET_P95_MS = 1.0
# Words rather than one repeated character, because redaction scans the text.
PROSE = ("the agent asked the search tool for recent results and the model returned "
         "a summary of each source with a brief quote and a link ") * 15
# A short streamed model chunk, and a tool result sized like the 2 KiB events
# of the ingestion target.
SHAPES = {
    "model_chunk": lambda run, index: run.model_chunk(index, {"text": "token " * 4}),
    "tool_completed_2kib": lambda run, index: run.tool_completed(
        "search", {"query": f"q{index}"}, {"text": PROSE[:2000]}),
}


class Acknowledge:
    """Accept every batch in-process, so no sample waits on a socket."""

    def __init__(self) -> None:
        self.events = 0

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        count = len(json.loads(body)["events"])
        self.events += count
        return Response(200, {}, json.dumps({"accepted": count, "duplicates": 0}).encode())


def measure(shape: str, calls: int, warmup: int) -> dict:
    transport = Acknowledge()
    client = AnvilClient(transport=transport)
    call = SHAPES[shape]
    samples = []
    with client, client.run("sdk-hot-path", run_id=uuid7(), stream_id=uuid7()) as run:
        for index in range(warmup + calls):
            # Calls back to back outpace the exporter and would overflow its
            # 2,000-event buffer, so drain it, untimed, every 500 calls.
            if index % 500 == 0:
                client.flush(30)
            started = time.perf_counter_ns()
            call(run, index)
            if index >= warmup:
                samples.append((time.perf_counter_ns() - started) / 1e6)
        client.flush(30)
    status = client.status
    # run.started, every call and run.completed must reach the transport; a
    # dropped event would mean the samples timed the overflow path instead.
    if status.dropped_events or status.failed_batches or transport.events != warmup + calls + 2:
        raise RuntimeError(f"capture lost events during the benchmark: {status}")
    return summary(samples)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--calls", type=int, default=10000)
    parser.add_argument("--warmup", type=int, default=1000)
    args = parser.parse_args()
    results = {shape: measure(shape, args.calls, args.warmup) for shape in SHAPES}
    met = all(result["p95"] < TARGET_P95_MS for result in results.values())
    report = {"benchmark": "sdk_hot_path", "environment": args.environment, "unit": "ms",
              "target": {"p95_ms": TARGET_P95_MS}, "target_met": met, "host": host(),
              "calls": args.calls, "warmup": args.warmup, "shapes": results}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"environment": args.environment, "target_met": met} | {
        shape: {stat: result[stat] for stat in ("p50", "p95", "p99", "max")}
        for shape, result in results.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
