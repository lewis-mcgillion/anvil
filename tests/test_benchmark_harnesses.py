"""The ingest and SDK hot-path harnesses measure what their targets name."""

import asyncio
import json
import unittest

import httpx

from benchmarks.measurement import host, summary


class SummaryTests(unittest.TestCase):
    def test_summary_keeps_raw_samples_and_percentiles(self):
        result = summary([float(value) for value in range(1, 101)])
        self.assertEqual(result["count"], 100)
        self.assertEqual(len(result["samples"]), 100)
        self.assertEqual((result["p50"], result["max"]), (50.5, 100.0))
        self.assertAlmostEqual(result["p95"], 95.05)
        self.assertAlmostEqual(result["p99"], 99.01)

    def test_host_names_the_machine_and_revision(self):
        details = host()
        for key in ("uname", "cpu", "cpu_count", "memory", "python", "revision", "measured_at"):
            self.assertIn(key, details)


class FakeApi:
    """An API that opens runs and accepts batches, refusing the first one with 429."""

    def __init__(self, throttle_first: int = 0):
        self.runs = 0
        self.batches = []
        self.throttle = throttle_first

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs"):
            self.runs += 1
            return httpx.Response(201, json={"id": f"run-{self.runs}", "stream_id": f"stream-{self.runs}"})
        if self.throttle:
            self.throttle -= 1
            return httpx.Response(429, headers={"Retry-After": "0"})
        events = json.loads(request.content)["events"]
        self.batches.append(events)
        return httpx.Response(200, json={"accepted": len(events), "duplicates": 0})


class IngestHarnessTests(unittest.TestCase):
    def test_events_are_two_kibibytes_and_sequenced(self):
        from benchmarks.ingest import EVENT_BYTES, event

        value = event("run", "stream", 7)
        self.assertEqual(len(json.dumps(value, separators=(",", ":"))), EVENT_BYTES)
        self.assertEqual((value["sequence"], value["type"]), (7, "model.chunk"))

    def test_lane_opens_a_new_run_before_the_run_limit(self):
        from benchmarks.ingest import BATCH_EVENTS, RUN_EVENTS, Lane

        api = FakeApi()

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="http://api") as client:
                lane = Lane(client, "project")
                for _ in range(RUN_EVENTS // BATCH_EVENTS + 1):
                    await lane.batch()
                return lane

        lane = asyncio.run(scenario())
        self.assertEqual((lane.runs, api.runs), (2, 2))
        self.assertEqual(lane.sequence, BATCH_EVENTS)

    def test_sustained_phase_honours_retry_after_and_counts_every_event(self):
        from benchmarks.ingest import sustained_phase

        api = FakeApi(throttle_first=2)

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="http://api") as client:
                return await sustained_phase(client, "project", rate=2000, seconds=1, lanes=2, server_pid=None)

        result = asyncio.run(scenario())
        self.assertEqual((result["batches"], result["accepted"]), (20, 2000))
        self.assertEqual(result["throttled"], 2)
        self.assertEqual(result["retry_after_seconds"], {"0": 2})
        self.assertEqual(sum(len(batch) for batch in api.batches), 2000)
        self.assertIsNone(result["stopped_behind_schedule_at_seconds"])
        self.assertEqual(result["latency_from_due_ms"]["count"], 20)


class SdkHotPathHarnessTests(unittest.TestCase):
    def test_every_capture_call_is_timed_and_delivered(self):
        from benchmarks.sdk_hot_path import SHAPES, measure

        for shape in SHAPES:
            result = measure(shape, calls=50, warmup=5)
            self.assertEqual(result["count"], 50)
            self.assertGreater(result["max"], 0)
