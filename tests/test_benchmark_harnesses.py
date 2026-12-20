"""The ingest, SDK hot-path, seek and comparison harnesses measure what their targets name."""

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


class Acknowledge:
    """Accept every SDK batch in-process and keep the events."""

    def __init__(self):
        self.events = []

    def post(self, path, body, idempotency_key, timeout):
        from anvil import Response

        events = json.loads(body)["events"]
        self.events.extend(events)
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


def recorded(events, variant):
    from anvil import AnvilClient
    from anvil._types import uuid7

    from benchmarks.workload import CAPTURE_POLICY, record_agent_run

    transport = Acknowledge()
    with AnvilClient(transport=transport, redaction=CAPTURE_POLICY) as client:
        _, cursors = record_agent_run(client, events, variant, run_id=uuid7(), stream_id=uuid7())
    return transport.events, cursors


class WorkloadTests(unittest.TestCase):
    def test_an_agent_run_has_exactly_the_requested_events(self):
        events, cursors = recorded(157, "baseline")
        self.assertEqual(len(events), 157)
        self.assertEqual([item["sequence"] for item in events], list(range(157)))
        self.assertEqual((events[0]["type"], events[-1]["type"]), ("run.started", "run.completed"))
        self.assertEqual({"model.chunk", "tool.requested", "tool.completed"} - {item["type"] for item in events}, set())
        # Every event between run.started and run.completed is a seek cursor.
        self.assertEqual(cursors, [item["event_id"] for item in events[1:-1]])

    def test_the_candidate_variant_diverges_from_the_baseline(self):
        from anvil_server.divergence import compare

        baseline, _ = recorded(400, "baseline")
        candidate, _ = recorded(400, "candidate")
        again, _ = recorded(400, "baseline")
        self.assertEqual(compare(baseline, again, baseline_complete=True, candidate_complete=True).deterministic, "pass")
        diverged = compare(baseline, candidate, baseline_complete=True, candidate_complete=True)
        self.assertEqual(diverged.deterministic, "fail")
        self.assertTrue(diverged.findings)


class SeekHarnessTests(unittest.TestCase):
    def test_the_timed_request_is_the_api_projection_endpoint(self):
        from starlette.routing import Match

        from anvil_server import app as app_module
        from benchmarks.seek import PROJECTION_PATH

        path = "/v1" + PROJECTION_PATH.format(project_id="0199b167-0000-7000-8000-000000000011",
                                              run_id="0199b167-0000-7000-8000-000000000021")
        scope = {"type": "http", "method": "GET", "path": path}
        endpoints = [route.endpoint for route in app_module.app.routes
                     if route.matches(scope)[0] is Match.FULL]
        self.assertEqual(endpoints, [app_module.get_projection])

    def test_the_seal_jobs_it_works_run_under_the_worker_limits(self):
        from unittest import mock

        import anvil_server.database as database
        from benchmarks import seek

        class Stop(Exception):
            pass

        seen = {}

        def engine_for(url, limits=None):
            seen["limits"] = limits
            raise Stop

        with mock.patch.object(database, "engine_for", engine_for):
            with self.assertRaises(Stop):
                asyncio.run(seek.run("http://127.0.0.1:1", {}, "postgresql+asyncpg://a:b@127.0.0.1:1/a",
                                     events=1, seeks=1, cold_seeks=1, restart_command="",
                                     random_seed=1))
        self.assertEqual(seen["limits"], database.worker_database_limits())

    def test_every_seek_is_timed_and_lands_on_its_cursor(self):
        from benchmarks.seek import measure

        cursors = [f"event-{index}" for index in range(1, 50)]
        requests = []

        def api(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            position = cursors.index(request.url.params["cursor"]) + 2
            return httpx.Response(200, json={"position": position, "event_count": 50,
                                             "projection_hash": "sha256:x", "projection": {}})

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="http://api") as client:
                return await measure(client, "project", "run", cursors, seeks=30, seed=7)

        result = asyncio.run(scenario())
        self.assertEqual(len(requests), 30)
        self.assertTrue(all(request.url.path == "/projects/project/runs/run/projection" for request in requests))
        self.assertEqual(result["event_count"], 50)
        self.assertEqual(result["seek_ms"]["count"], 30)
        self.assertEqual(len(result["positions"]), 30)
        self.assertNotIn("first_seek_ms", result)

    def test_a_seek_that_lands_elsewhere_fails_the_benchmark(self):
        from benchmarks.seek import measure

        def api(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"position": 1, "event_count": 3})

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="http://api") as client:
                return await measure(client, "project", "run", ["a", "b"], seeks=5, seed=1)

        with self.assertRaises(RuntimeError):
            asyncio.run(scenario())


def projection_api(cursors_by_run, requests):
    """A playback API over several recordings; cursor ``i`` of a run lands on ``i + 2``."""

    def api(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        run_id = request.url.path.split("/")[4]
        cursors = cursors_by_run[run_id]
        position = cursors.index(request.url.params["cursor"]) + 2
        return httpx.Response(200, json={"position": position, "event_count": len(cursors) + 2,
                                         "projection_hash": "sha256:x", "projection": {}})

    return api


class ColdSeekTests(unittest.TestCase):
    def test_each_cold_seek_follows_a_restart_and_reads_a_recording_not_seen_before(self):
        from benchmarks.seek import measure_cold

        recordings = [(f"run-{number}", [f"r{number}-e{index}" for index in range(1, 40)])
                      for number in range(25)]
        requests, events = [], []

        async def restart():
            events.append(("restart", len(requests)))

        async def scenario():
            transport = httpx.MockTransport(projection_api(dict(recordings), requests))
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                return await measure_cold(client, "project", recordings, restart, seed=3)

        result = asyncio.run(scenario())
        # One restart before every seek, and one seek per recording, each to a new run.
        self.assertEqual(events, [("restart", number) for number in range(25)])
        self.assertEqual([request.url.path.split("/")[4] for request in requests],
                         [run_id for run_id, _ in recordings])
        self.assertEqual(result["run_ids"], [run_id for run_id, _ in recordings])
        self.assertEqual(result["seek_ms"]["count"], 25)
        self.assertEqual(len(result["positions"]), 25)

    def test_a_recording_used_twice_is_not_a_cold_seek(self):
        from benchmarks.seek import measure_cold

        recordings = [("run-a", ["a1", "a2"]), ("run-a", ["a1", "a2"])]

        async def restart():
            pass

        async def scenario():
            transport = httpx.MockTransport(projection_api(dict(recordings), []))
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                return await measure_cold(client, "project", recordings, restart, seed=3)

        with self.assertRaises(ValueError):
            asyncio.run(scenario())


def seek_result(milliseconds, count):
    return {"event_count": 10_000, "positions": [2] * count,
            "seek_ms": summary([float(milliseconds)] * count)}


class SeekReportTests(unittest.TestCase):
    def test_a_report_with_only_warm_seeks_is_refused(self):
        from benchmarks.seek import report

        for cold in (None, {"seek_ms": {"count": 0}}, seek_result(300, 19)):
            with self.subTest(cold=None if cold is None else cold["seek_ms"]["count"]):
                with self.assertRaises(ValueError):
                    report(warm=seek_result(100, 200), cold=cold)

    def test_the_target_is_judged_on_the_cold_p95_and_both_are_reported(self):
        from benchmarks.seek import MIN_COLD_SEEKS, report

        slow_cold = report(warm=seek_result(100, 200), cold=seek_result(300, MIN_COLD_SEEKS))
        self.assertFalse(slow_cold["target_met"])
        self.assertEqual(slow_cold["target"]["judged_on"], "cold")
        self.assertEqual(slow_cold["warm"]["seek_ms"]["p95"], 100.0)
        self.assertEqual(slow_cold["cold"]["seek_ms"]["p95"], 300.0)
        self.assertNotIn("seek_ms", slow_cold)
        fast_cold = report(warm=seek_result(100, 200), cold=seek_result(200, MIN_COLD_SEEKS))
        self.assertTrue(fast_cold["target_met"])
        self.assertGreaterEqual(MIN_COLD_SEEKS, 20)


class ComparisonHarnessTests(unittest.TestCase):
    def test_the_timed_call_is_the_worker_comparison_job(self):
        from anvil_server import comparisons, worker

        from benchmarks import comparison

        self.assertIs(comparison.comparisons, comparisons)
        self.assertIs(worker.PROCESSORS["comparison"], comparisons.process_comparison)

    def test_each_repeat_queues_and_times_one_comparison(self):
        from unittest import mock

        from anvil_server import comparisons

        from benchmarks.comparison import measure

        processed = []

        async def create(engine, project_id, *, baseline_recording_id, candidate_run_id, judge_profile=None):
            return {"comparison_id": f"c{len(processed)}", "job_id": f"j{len(processed)}", "status": "queued"}

        async def process(engine, project_id, job_id):
            processed.append(job_id)
            return True

        async def read(engine, project_id, comparison_id):
            return {"id": comparison_id, "status": "succeeded", "deterministic": "fail",
                    "judge": "not_run", "infrastructure": "ok", "alignment_confidence": 1.0}

        async def findings(engine, project_id, comparison_id, **kwargs):
            return [{"category": "tool_result"}] * 3, None

        with mock.patch.object(comparisons, "create_comparison", create), \
                mock.patch.object(comparisons, "process_comparison", process), \
                mock.patch.object(comparisons, "get_comparison", read), \
                mock.patch.object(comparisons, "list_divergences", findings):
            result = asyncio.run(measure(None, "project", "recording", "run", repeats=4))
        self.assertEqual(processed, ["j0", "j1", "j2", "j3"])
        self.assertEqual(result["wall_seconds"]["count"], 4)
        self.assertEqual(result["comparisons"][0]["deterministic"], "fail")
        self.assertEqual(result["comparisons"][0]["divergences"], 3)

    def test_a_comparison_that_does_not_succeed_fails_the_benchmark(self):
        from unittest import mock

        from anvil_server import comparisons

        from benchmarks.comparison import measure

        async def create(engine, project_id, **kwargs):
            return {"comparison_id": "c", "job_id": "j", "status": "queued"}

        async def process(engine, project_id, job_id):
            return False

        with mock.patch.object(comparisons, "create_comparison", create), \
                mock.patch.object(comparisons, "process_comparison", process):
            with self.assertRaises(RuntimeError):
                asyncio.run(measure(None, "project", "recording", "run", repeats=1))
