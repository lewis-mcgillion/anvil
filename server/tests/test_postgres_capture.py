"""Capture contract against real PostgreSQL: SDK uploads, size bounds and quotas."""

import asyncio
import base64
import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil import (AnvilClient, CaptureError, CaptureIncomplete, ExporterConfig, RedactionPolicy,
                   Response, Spool, SpoolConfig)
from anvil._transport import HTTPTransport, batch_path
from anvil_server.app import app
from anvil_server.auth import issue_key, key_hash
from anvil_server.bundles import MAX_ARTIFACT
from anvil_server.database import project_connection
from anvil_server.capture import create_run, seal_run
from anvil_server.events import MAX_EVENT_BYTES, MAX_RUN_BYTES, Event, accept_batch
from anvil_server.quota import CaptureLimits, claim_in_flight_slot
from anvil_server.worker import process_seal

from test_postgres_integration import PROJECT, _key, engine, new_uuid7  # noqa: F401

ORGANIZATION = "0199b167-0000-7000-8000-000000000001"

FIXTURE = Path(__file__).parents[2] / "fixtures/conformance/v1/parallel-calls.json"
CURSOR_SECRET = b"0123456789abcdef0123456789abcdef"


class LiveServer:
    def __init__(self, application):
        self.server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0,
                                                    log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/v1"

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)


def _replay_fixture(run) -> list[str]:
    """Emit the conformance fixture's tool calls through the public SDK hooks."""
    fixture = json.loads(FIXTURE.read_text())
    ids = []
    for event in fixture["events"]:
        payload = event["payload"]
        if event["type"] == "tool.requested":
            ids.append(run.tool_requested(payload["tool_name"], payload["arguments"]))
        elif event["type"] == "tool.completed":
            ids.append(run.tool_completed(payload["tool_name"], {}, payload["result"]))
    return ids


@pytest.mark.asyncio
async def test_sdk_exporter_uploads_fixture_to_real_server(engine, monkeypatch):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    policy = RedactionPolicy(allow=("/arguments", "/result"))

    def upload(endpoint):
        with AnvilClient(endpoint, capture, project_id=str(PROJECT), redaction=policy) as sdk:
            with sdk.run("fixture-agent") as run:
                emitted = _replay_fixture(run)
            sdk.flush(timeout=10)
            assert not sdk.status.incomplete, sdk.status
        return run.run_id, emitted

    with LiveServer(app) as endpoint:
        run_id, emitted = await asyncio.to_thread(upload, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run_id}/events",
                                    params={"project_id": str(PROJECT), "limit": 500},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    stored = response.json()["items"]
    stored_ids = [item["event_id"] for item in stored]
    assert len(stored_ids) == len(emitted) + 2
    assert set(emitted) <= set(stored_ids)
    assert [item["type"] for item in stored][0] == "run.started"
    assert [item["type"] for item in stored][-1] == "run.completed"
    assert [item["sequence"] for item in stored] == list(range(len(stored)))


@pytest.mark.asyncio
async def test_sdk_attaches_to_a_run_created_through_the_api(engine, monkeypatch):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())

    def attach(endpoint):
        created = HTTPTransport(endpoint, capture).post(
            f"/projects/{PROJECT}/runs",
            json.dumps({"agent_name": "a", "adapter": "manual", "adapter_version": "1"}).encode(),
            str(new_uuid7()), 5.0)
        assert created.status == 201, created.body
        run = json.loads(created.body)
        with AnvilClient(endpoint, capture, project_id=str(PROJECT),
                         redaction=RedactionPolicy(allow=("/content",))) as sdk:
            with sdk.run("a", run_id=run["id"], stream_id=run["stream_id"]) as capture_run:
                capture_run.message("user", "hello")
        assert not sdk.status.incomplete, sdk.status
        return run

    with LiveServer(app) as endpoint:
        run = await asyncio.to_thread(attach, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run['id']}/events",
                                    params={"project_id": str(PROJECT), "limit": 500},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    stored = response.json()["items"]
    assert [(item["type"], item["sequence"], item["stream_id"]) for item in stored] == [
        ("run.started", 0, run["stream_id"]),
        ("message.created", 1, run["stream_id"]),
        ("run.completed", 2, run["stream_id"]),
    ]


class OutageTransport:
    """Real HTTP transport that serves scripted refusals to armed event batches."""

    def __init__(self, inner):
        self.inner = inner
        self.refusals: list[Response] = []
        self.forwarded: list[int] = []

    def post(self, path, body, idempotency_key, timeout):
        # The SDK appends ?project_id=... to batch paths (anvil._transport.batch_path).
        batch = path.split("?")[0].endswith("events:batch")
        if batch and self.refusals:
            return self.refusals.pop(0)
        response = self.inner.post(path, body, idempotency_key, timeout)
        if batch:
            self.forwarded.append(response.status)
        return response


async def _capture_through_outage(engine, monkeypatch, refusals, later_messages):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    assert batch_path(str(new_uuid7()), str(PROJECT)).split("?")[0].endswith("events:batch")

    def upload(endpoint):
        transport = OutageTransport(HTTPTransport(endpoint, capture))
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)))
        with sdk.run("outage-agent") as run:
            sdk.flush(timeout=10)
            transport.refusals = list(refusals)
            run.message("user", "during outage")
            with pytest.raises(CaptureIncomplete):
                sdk.flush(timeout=10)
            assert not transport.refusals
            for index in range(later_messages):
                run.message("user", f"after outage {index}")
        with pytest.raises(CaptureIncomplete):
            sdk.close(timeout=10)
        return run.run_id, transport, sdk.status

    with LiveServer(app) as endpoint:
        run_id, transport, status = await asyncio.to_thread(upload, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run_id}/events",
                                    params={"project_id": str(PROJECT), "limit": 500},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    stored = response.json()["items"]
    assert [item["sequence"] for item in stored] == list(range(len(stored)))
    gaps = [item for item in stored if item["type"] == "capture.gap"]
    assert len(gaps) == 1
    assert gaps[0]["payload"]["reason"] == "exporter_failure"
    assert gaps[0]["payload"]["expected_count"] == 1
    assert gaps[0]["payload"]["after_sequence"] == gaps[0]["sequence"] - 1
    assert [item["type"] for item in stored].count("message.created") == later_messages
    assert stored[0]["type"] == "run.started"
    assert stored[-1]["type"] == "run.completed"
    assert 409 not in transport.forwarded, transport.forwarded
    assert status.failed_batches == 1
    return status


@pytest.mark.asyncio
async def test_sdk_reuses_sequences_after_three_503s_so_the_run_is_stored(engine, monkeypatch):
    status = await _capture_through_outage(
        engine, monkeypatch, [Response(503, {}, b"")] * 3, later_messages=5)
    assert status.dropped_events == 1


@pytest.mark.asyncio
async def test_sdk_reuses_sequences_after_long_retry_after_429(engine, monkeypatch):
    await _capture_through_outage(
        engine, monkeypatch, [Response(429, {"Retry-After": "30"}, b"")], later_messages=1)


class HeldFirstBatchTransport:
    """Real HTTP transport that holds the first event batch until released, so a backlog builds up.

    Every request gets a fixed, generous socket timeout rather than the one the
    exporter asks for, so whether a batch is accepted never depends on how fast
    this machine ingests it. The timeouts the exporter asked for are recorded,
    so a test can still check them exactly (issue #492). The idempotency key
    of every batch attempt is recorded before it is sent, so an attempt that
    raised, as a client timeout does, is counted too.
    """

    TIMEOUT = 120.0

    def __init__(self, inner):
        self.inner = inner
        self.release = threading.Event()
        self.statuses: list[int] = []
        self.sizes: list[int] = []
        self.bodies: list[int] = []
        self.timeouts: list[float] = []
        self.keys: list[str] = []

    def post(self, path, body, idempotency_key, timeout):
        batch = path.split("?")[0].endswith("events:batch")
        if batch:
            if not self.keys:
                assert self.release.wait(60)
            self.keys.append(idempotency_key)
        response = self.inner.post(path, body, idempotency_key, self.TIMEOUT)
        if batch:
            self.statuses.append(response.status)
            self.sizes.append(len(json.loads(body)["events"]))
            self.bodies.append(len(body))
            self.timeouts.append(timeout)
        return response


@pytest.mark.asyncio
async def test_sdk_batches_of_large_events_fit_the_servers_batch_limit(engine, monkeypatch):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())

    def upload(endpoint):
        transport = HeldFirstBatchTransport(HTTPTransport(endpoint, capture))
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)))
        with sdk.run("backlog-agent") as run:
            for index in range(900):
                run.message("user", f"{index:06d}" + "x" * 10_000)
            transport.release.set()
        try:
            sdk.close(timeout=60)
        except CaptureIncomplete:
            pass  # Reported through the status assertions below, which name the cause.
        return run.run_id, transport, sdk.status

    with LiveServer(app) as endpoint:
        run_id, transport, status = await asyncio.to_thread(upload, endpoint)
    statuses, sizes = transport.statuses, transport.sizes
    assert 413 not in statuses, statuses
    assert set(statuses) == {200}, statuses
    # Each batch was attempted exactly once: no attempt raised, timed out or
    # was retried, and every attempt got a response.
    assert len(set(transport.keys)) == len(transport.keys) == len(statuses), (transport.keys, sizes)
    assert sum(sizes) == 902, sizes
    assert max(sizes) > 300, sizes  # A batch near the 4 MiB boundary was formed.
    assert max(transport.bodies) > 3.5 * 1024 * 1024, transport.bodies
    # The exporter asked for a timeout scaled to each batch's size.
    config = ExporterConfig()
    assert transport.timeouts == [config.timeout_for(size) for size in transport.bodies]
    assert max(transport.timeouts) > 7.0, transport.timeouts
    assert status.dropped_events == 0, status
    assert status.failed_batches == 0, status

    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    stored, cursor = [], None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        while True:
            params = {"project_id": str(PROJECT), "limit": 500} | ({"cursor": cursor} if cursor else {})
            response = await client.get(f"/v1/runs/{run_id}/events", params=params,
                                        headers={"Authorization": f"Bearer {reader}"})
            assert response.status_code == 200, response.text
            stored.extend(response.json()["items"])
            cursor = response.json().get("next_cursor")
            if cursor is None:
                break
    assert len(stored) == 902
    assert [item["sequence"] for item in stored] == list(range(902))


@pytest.mark.asyncio
async def test_spool_drains_an_outage_of_several_batches_into_a_real_server(
        engine, monkeypatch, tmp_path):
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    directory = tmp_path / "spool"

    def wait_for(condition):
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, "condition not reached"
            time.sleep(0.005)

    def capture_through_outage(endpoint):
        transport = OutageTransport(HTTPTransport(endpoint, capture))
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)),
                          exporter=ExporterConfig(max_attempts=1, max_retry_delay=0.05),
                          spool=SpoolConfig(directory=directory))
        with sdk.run("spool-agent") as run:
            sdk.flush(timeout=10)
            transport.refusals = [Response(503, {}, b"")] * 1000
            for index in range(3):
                run.message("user", f"during outage {index}")
                wait_for(lambda: sdk.spool.status.records == index + 1)
        wait_for(lambda: sdk.spool.status.records == 4)
        with pytest.raises(CaptureIncomplete):
            sdk.close(timeout=0.2)
        return run.run_id

    def drain(endpoint):
        # A new process: nothing but the spool directory survives.
        spool = Spool(SpoolConfig(directory=directory))
        first = spool.drain(HTTPTransport(endpoint, capture), project_id=str(PROJECT))
        records = spool.status.records
        second = Spool(SpoolConfig(directory=directory)).drain(
            HTTPTransport(endpoint, capture), project_id=str(PROJECT))
        return first, records, second

    with LiveServer(app) as endpoint:
        run_id = await asyncio.to_thread(capture_through_outage, endpoint)
        first, records, second = await asyncio.to_thread(drain, endpoint)
    # The outage's gap marker was refused too, so close() spooled it (#507).
    assert (first, records, second) == (5, 0, 0)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run_id}/events",
                                    params={"project_id": str(PROJECT), "limit": 500},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    stored = response.json()["items"]
    assert [item["sequence"] for item in stored] == [0, 1, 2, 3, 4, 5]
    assert [item["type"] for item in stored] == [
        "run.started", "message.created", "message.created", "message.created", "run.completed",
        "capture.gap"]
    assert [item["payload"]["content"] for item in stored[1:4]] == [
        "during outage 0", "during outage 1", "during outage 2"]
    assert stored[5]["payload"]["reason"] == "exporter_failure"
    assert stored[5]["payload"]["after_sequence"] == 4
    assert len({item["event_id"] for item in stored}) == 6


class _Unreachable:
    """A transport that never reaches a server, so every event is spooled."""

    def post(self, path, body, idempotency_key, timeout):
        raise CaptureError("server unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("second_stream_known", [True, False], ids=["known", "unknown"])
async def test_spool_drain_sends_each_stream_of_a_run_in_its_own_batch(
        engine, monkeypatch, tmp_path, second_stream_known):
    # Issue #506: the server refuses a batch whose events carry more than one
    # stream_id, so a drain that mixed a run's streams lost all of them.
    capture = await _key(engine, ["capture:write"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    run_id, first = await create_run(engine, PROJECT, agent_name="spool-agent", adapter="x",
                                     adapter_version="1", trace_id="0" * 32)
    second = new_uuid7()
    if second_stream_known:
        async with project_connection(engine, PROJECT) as connection:
            await connection.execute(text("""
                INSERT INTO run_streams(id, run_id, project_id, name)
                VALUES (:stream, :run, :project, 'second')
            """), {"stream": second, "run": run_id, "project": PROJECT})
    directory = tmp_path / "spool"
    sdk = AnvilClient(project_id=str(PROJECT), transport=_Unreachable(),
                      redaction=RedactionPolicy(allow=("/content",)),
                      spool=SpoolConfig(directory=directory))
    # Both captures are open at once, so the spool interleaves their streams.
    with sdk.run("spool-agent", run_id=str(run_id), stream_id=str(first)) as one, \
            sdk.run("spool-agent", run_id=str(run_id), stream_id=str(second)) as two:
        for index in range(2):
            one.message("user", f"first {index}")
            two.message("user", f"second {index}")
    with pytest.raises(CaptureIncomplete):
        sdk.close(timeout=1)
    # A batch close() spooled may fail after it returns; the worker then
    # spools its marker, after close()'s records (#518, #520).
    sdk._exporter._thread.join(10)
    assert not sdk._exporter._thread.is_alive()
    # Eight events, and each stream's capture.gap markers, which failed to
    # send too and are spooled rather than dropped (#507).
    spooled = sdk.spool.status.records
    assert spooled > 8

    def drain(endpoint):
        spool = Spool(SpoolConfig(directory=directory))
        accepted = spool.drain(HTTPTransport(endpoint, capture), project_id=str(PROJECT))
        return accepted, spool.status

    with LiveServer(app) as endpoint:
        accepted, status = await asyncio.to_thread(drain, endpoint)
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT stream_id, sequence, event_type, payload->>'content' AS content
            FROM events WHERE run_id = :run AND project_id = :project
            ORDER BY stream_id, sequence
        """), {"run": run_id, "project": PROJECT})).mappings().all()
    stored, sequences, gaps = {}, {}, {}
    for row in rows:
        sequences.setdefault(row["stream_id"], []).append(row["sequence"])
        if row["event_type"] == "capture.gap":
            gaps[row["stream_id"]] = gaps.get(row["stream_id"], 0) + 1
        else:
            stored.setdefault(row["stream_id"], []).append((row["event_type"], row["content"]))
    expected = {
        stream: [("run.started", None), ("message.created", f"{name} 0"),
                 ("message.created", f"{name} 1"), ("run.completed", None)]
        for stream, name in ((first, "first"), (second, "second"))}
    assert all(numbers == list(range(len(numbers))) for numbers in sequences.values())
    if second_stream_known:
        assert (accepted, status.drained, status.rejected) == (spooled, spooled, 0)
        assert stored == expected
        assert set(gaps) == {first, second}
    else:
        assert (accepted, status.drained) == (len(rows), len(rows))
        assert status.rejected == spooled - len(rows)
        assert stored == {first: expected[first]}
        assert set(gaps) == {first}
    assert status.records == 0


class _HoldsWhenArmed:
    """Real HTTP transport that, once armed, holds matching event batches until released, then fails them."""

    def __init__(self, inner, holds=lambda events: True):
        self.inner, self.holds = inner, holds
        self.armed = False
        self.entered, self.release = threading.Event(), threading.Event()

    def post(self, path, body, idempotency_key, timeout):
        batch = path.split("?")[0].endswith("events:batch")
        if batch and self.armed and self.holds(json.loads(body)["events"]):
            self.entered.set()
            self.release.wait(timeout)
            raise CaptureError("test transport timeout")
        return self.inner.post(path, body, idempotency_key, timeout)


async def _drained_gap_run(engine, monkeypatch, tmp_path, gap_in_flight):
    """Capture a run whose gap marker is unsent at close, drain the spool, return the stored stream."""
    capture = await _key(engine, ["capture:write"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    directory = tmp_path / "spool"

    def capture_and_close(endpoint):
        holds = (lambda events: events[0]["type"] == "capture.gap") if gap_in_flight \
            else (lambda events: True)
        transport = _HoldsWhenArmed(HTTPTransport(endpoint, capture), holds)
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)),
                          exporter=ExporterConfig(request_timeout=60.0, max_attempts=1),
                          spool=SpoolConfig(directory=directory))
        with sdk.run("gap-agent") as run:
            sdk.flush(timeout=10)
            transport.armed = True
            if gap_in_flight:
                run.message("user", "x" * 300_000)
                assert transport.entered.wait(10)
            else:
                run.message("user", "in flight")
                assert transport.entered.wait(10)
                run.message("user", "x" * 300_000)
            run.message("user", "after")
        with pytest.raises(CaptureIncomplete):
            sdk.close(timeout=0.5)
        # The held request now fails; the worker must not spool anything again.
        transport.release.set()
        sdk._exporter._thread.join(10)
        return run.run_id, sdk.spool.status.records

    def drain(endpoint):
        # A new process: nothing but the spool directory survives.
        spool = Spool(SpoolConfig(directory=directory))
        return spool.drain(HTTPTransport(endpoint, capture), project_id=str(PROJECT)), spool.status

    with LiveServer(app) as endpoint:
        run_id, spooled = await asyncio.to_thread(capture_and_close, endpoint)
        accepted, status = await asyncio.to_thread(drain, endpoint)
    assert (accepted, status.rejected, status.records) == (spooled, 0, 0)
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT sequence, event_type, payload FROM events
            WHERE run_id = :run AND project_id = :project ORDER BY stream_id, sequence
        """), {"run": UUID(run_id), "project": PROJECT})).mappings().all()
    return [(row["sequence"], row["event_type"], row["payload"]) for row in rows]


@pytest.mark.asyncio
async def test_a_gap_pending_at_close_reaches_the_server_through_the_spool(
        engine, monkeypatch, tmp_path):
    # Issue #507: the drained run used to read 0..3 with no capture.gap,
    # indistinguishable from a complete capture.
    stored = await _drained_gap_run(engine, monkeypatch, tmp_path, gap_in_flight=False)
    # The in-flight batch close() spooled then failed, so the worker spooled
    # its marker after the stream (#518).
    assert [(sequence, kind) for sequence, kind, _ in stored] == [
        (0, "run.started"), (1, "message.created"), (2, "capture.gap"),
        (3, "message.created"), (4, "run.completed"), (5, "capture.gap")]
    gap = stored[2][2]
    assert (gap["after_sequence"], gap["reason"], gap["expected_count"]) == (1, "size_limit", 1)
    late = stored[5][2]
    assert (late["after_sequence"], late["reason"], late["expected_count"]) == (4, "exporter_failure", 1)
    assert [stored[1][2]["content"], stored[3][2]["content"]] == ["in flight", "after"]


@pytest.mark.asyncio
async def test_a_gap_in_flight_at_close_reaches_the_server_once(engine, monkeypatch, tmp_path):
    stored = await _drained_gap_run(engine, monkeypatch, tmp_path, gap_in_flight=True)
    assert [(sequence, kind) for sequence, kind, _ in stored] == [
        (0, "run.started"), (1, "capture.gap"), (2, "message.created"), (3, "run.completed")]
    gap = stored[1][2]
    assert (gap["after_sequence"], gap["reason"], gap["expected_count"]) == (0, "size_limit", 1)


class _HoldsContent:
    """Real HTTP transport that holds the event batch carrying ``content`` until released, then sends it."""

    def __init__(self, inner, content):
        self.inner, self.content = inner, content
        self.entered, self.release = threading.Event(), threading.Event()

    def post(self, path, body, idempotency_key, timeout):
        if path.split("?")[0].endswith("events:batch") and self.content in [
                item["payload"].get("content") for item in json.loads(body)["events"]]:
            self.entered.set()
            self.release.wait(timeout)
        return self.inner.post(path, body, idempotency_key, timeout)


@pytest.mark.asyncio
async def test_a_drop_while_another_runs_marker_is_pending_never_seals_complete(
        engine, monkeypatch):
    # Issue #518: with min(max_events, 128) markers pending, a further
    # stream's buffer_overflow drop got no marker, so its run sealed complete.
    capture = await _key(engine, ["capture:write"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    runs = [await create_run(engine, PROJECT, agent_name="gap-agent", adapter="x",
                             adapter_version="1", trace_id="0" * 32) for _ in range(2)]

    def capture_both(endpoint):
        transport = _HoldsContent(HTTPTransport(endpoint, capture), "held")
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)),
                          exporter=ExporterConfig(max_events=1, request_timeout=10.0, max_attempts=1))
        (first, first_stream), (second, second_stream) = runs
        with sdk.run("gap-agent", run_id=str(first), stream_id=str(first_stream)) as one:
            sdk.flush(timeout=10)
            with sdk.run("gap-agent", run_id=str(second), stream_id=str(second_stream)) as two:
                sdk.flush(timeout=10)
                one.message("user", "held")
                assert transport.entered.wait(10)
                # The queue is full: the first run's drop takes the one
                # marker slot the old limit allowed, then the second's.
                one.message("user", "first lost")
                two.message("user", "second lost")
                transport.release.set()
                with pytest.raises(CaptureIncomplete):
                    sdk.flush(timeout=10)
                # One at a time, so no later event of either run overflows.
                two.message("user", "second after")
                with pytest.raises(CaptureIncomplete):
                    sdk.flush(timeout=10)
            with pytest.raises(CaptureIncomplete):
                sdk.flush(timeout=10)
        with pytest.raises(CaptureIncomplete):
            sdk.close(timeout=10)

    with LiveServer(app) as endpoint:
        await asyncio.to_thread(capture_both, endpoint)
    second = runs[1][0]
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT event_type, payload FROM events
            WHERE run_id = :run AND project_id = :project ORDER BY sequence
        """), {"run": second, "project": PROJECT})).mappings().all()
    sealed = await seal_run(engine, PROJECT, second, acknowledge_incomplete=True)
    assert sealed["manifest"]["capture_completeness"] == "sealed_incomplete"
    assert [row["payload"].get("content") for row in rows if row["event_type"] == "message.created"] == [
        "second after"]
    assert [(row["event_type"], row["payload"].get("reason")) for row in rows
            if row["event_type"] == "capture.gap"] == [("capture.gap", "buffer_overflow")]


@pytest.mark.asyncio
async def test_a_stream_keeps_its_own_gap_when_the_server_rejects_another_streams(
        engine, monkeypatch):
    # Issue #520 review: a stream's drop folded into another stream's pending
    # marker was lost when the server rejected that marker, and the run
    # sealed complete. Every stream that drops an event keeps its own marker.
    capture = await _key(engine, ["capture:write"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    run_id, first = await create_run(engine, PROJECT, agent_name="gap-agent", adapter="x",
                                     adapter_version="1", trace_id="0" * 32)
    # The server knows no such stream, so it rejects every event of it.
    unknown = new_uuid7()

    def capture_both(endpoint):
        transport = _HoldsContent(HTTPTransport(endpoint, capture), "held")
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)),
                          exporter=ExporterConfig(max_events=1, request_timeout=10.0, max_attempts=1))
        with sdk.run("gap-agent", run_id=str(run_id), stream_id=str(first)) as one:
            sdk.flush(timeout=10)
            with sdk.run("gap-agent", run_id=str(run_id), stream_id=str(unknown)) as two:
                with pytest.raises(CaptureIncomplete):
                    sdk.flush(timeout=10)
                one.message("user", "held")
                assert transport.entered.wait(10)
                # The queue is full. The unknown stream drops an event first,
                # then the known one: each keeps a marker of its own.
                two.message("user", "unknown lost")
                one.message("user", "first lost")
                assert sorted(sdk._exporter._gaps) == sorted(
                    [(str(run_id), str(first)), (str(run_id), str(unknown))])
                transport.release.set()
                with pytest.raises(CaptureIncomplete):
                    sdk.flush(timeout=10)
            with pytest.raises(CaptureIncomplete):
                sdk.flush(timeout=10)
        with pytest.raises(CaptureIncomplete):
            sdk.close(timeout=10)

    with LiveServer(app) as endpoint:
        await asyncio.to_thread(capture_both, endpoint)
    async with project_connection(engine, PROJECT) as connection:
        rows = (await connection.execute(text("""
            SELECT stream_id, sequence, event_type, payload FROM events
            WHERE run_id = :run AND project_id = :project ORDER BY stream_id, sequence
        """), {"run": run_id, "project": PROJECT})).mappings().all()
    assert {row["stream_id"] for row in rows} == {first}
    assert [(row["sequence"], row["event_type"], row["payload"].get("content"),
             row["payload"].get("reason")) for row in rows] == [
        (0, "run.started", None, None), (1, "message.created", "held", None),
        (2, "capture.gap", None, "buffer_overflow"), (3, "run.completed", None, None)]
    sealed = await seal_run(engine, PROJECT, run_id, acknowledge_incomplete=True)
    assert sealed["manifest"]["capture_completeness"] == "sealed_incomplete"


async def _project(engine, scopes=("capture:write",)):
    """A fresh project and key, so size and quota state never leaks between tests."""
    project, principal, key_id, token = new_uuid7(), new_uuid7(), new_uuid7(), issue_key()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO projects(id, organization_id, slug, name)
            VALUES (:id, :organization, :slug, 'capture')
        """), {"id": project, "organization": ORGANIZATION, "slug": "p" + project.hex[:20]})
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'service')
        """), {"id": principal, "organization": ORGANIZATION, "subject": str(principal)})
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash,
              CAST(:scopes AS text[]))
        """), {"id": key_id, "organization": ORGANIZATION, "project": project,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token), "scopes": list(scopes)})
    return project, {"Authorization": f"Bearer {token}"}


async def _project_headers(engine, project, scopes=("capture:write",)):
    """Another key for an existing project."""
    principal, key_id, token = new_uuid7(), new_uuid7(), issue_key()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'service')
        """), {"id": principal, "organization": ORGANIZATION, "subject": str(principal)})
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            INSERT INTO api_keys(id, organization_id, project_id, principal_id,
              name, key_prefix, key_hash, scopes)
            VALUES (:id, :organization, :project, :principal, :name, :prefix, :hash,
              CAST(:scopes AS text[]))
        """), {"id": key_id, "organization": ORGANIZATION, "project": project,
               "principal": principal, "name": str(key_id), "prefix": token[:16],
               "hash": key_hash(token), "scopes": list(scopes)})
    return {"Authorization": f"Bearer {token}"}


async def _open_run(client, project, headers):
    response = await client.post(f"/v1/projects/{project}/runs", headers={
        **headers, "Idempotency-Key": str(new_uuid7())},
        json={"agent_name": "agent", "adapter": "manual", "adapter_version": "1"})
    assert response.status_code == 201, response.text
    return response.json()["id"], response.json()["stream_id"]


def _event(run_id, stream_id, sequence, payload):
    return {"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
            "stream_id": stream_id, "sequence": sequence, "type": "message.created",
            "occurred_at": datetime.now(timezone.utc).isoformat(), "payload": payload}


def _artifact(size, name):
    return {"name": name, "content_type": "application/octet-stream",
            "content_base64": base64.b64encode(os.urandom(size)).decode()}


@pytest_asyncio.fixture
async def api(engine):
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _too_large(response):
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "payload_too_large"


async def _event_count(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text(
            "SELECT count(*) FROM events WHERE project_id = :project AND run_id = :run"),
            {"project": project, "run": run_id})).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["ingest", "seal"])
@pytest.mark.parametrize(("state", "status", "code"), [
    ("missing", 404, "not_found"),
    ("other_project", 404, "not_found"),
    ("sealing", 409, "conflict"),
    ("sealed_complete", 409, "conflict"),
])
async def test_capture_write_status_distinguishes_missing_and_closed_runs(
        engine, api, endpoint, state, status, code):
    project, headers = await _project(engine)
    if state == "missing":
        run_id, stream_id = str(new_uuid7()), str(new_uuid7())
    elif state == "other_project":
        other_project, other_headers = await _project(engine)
        run_id, stream_id = await _open_run(api, other_project, other_headers)
    else:
        run_id, stream_id = await _open_run(api, project, headers)
        async with project_connection(engine, project) as connection:
            await connection.execute(text("""
                UPDATE runs SET capture_status = :state
                WHERE project_id = :project AND id = :run
            """), {"state": state, "project": project, "run": run_id})

    if endpoint == "ingest":
        response = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                                  headers=headers,
                                  json={"events": [_event(run_id, stream_id, 0, {})]})
    else:
        response = await api.post(f"/v1/projects/{project}/runs/{run_id}:seal",
                                  headers=headers)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code


@pytest.mark.asyncio
async def test_keyed_create_run_retry_returns_current_state_then_conflict_once_deleted(engine, api):
    """A keyed retry re-reads the run, and a run deleted since is 409, not 500 (issue #543)."""
    from anvil_server.repositories import RunRepository

    project, headers = await _project(engine)
    request = {"headers": {**headers, "Idempotency-Key": str(new_uuid7())},
               "json": {"agent_name": "agent", "adapter": "manual", "adapter_version": "1"}}
    first = await api.post(f"/v1/projects/{project}/runs", **request)
    assert first.status_code == 201, first.text
    run_id = first.json()["id"]
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE runs SET capture_status = 'sealing' WHERE project_id = :project AND id = :run
        """), {"project": project, "run": run_id})

    retry = await api.post(f"/v1/projects/{project}/runs", **request)
    assert retry.status_code == 201, retry.text
    assert (retry.json()["id"], retry.json()["stream_id"]) == (run_id, first.json()["stream_id"])
    assert retry.json()["capture_state"] == "sealing"

    assert await RunRepository(engine).delete(project, UUID(run_id))
    after_deletion = await api.post(f"/v1/projects/{project}/runs", **request)
    assert after_deletion.status_code == 409, after_deletion.text
    assert after_deletion.json()["code"] == "conflict"


@pytest.mark.asyncio
async def test_oversized_event_is_413_without_partial_write(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    small = _event(run_id, stream_id, 0, {"content": "ok"})
    large = _event(run_id, stream_id, 1, {"content": "x" * MAX_EVENT_BYTES})
    response = await api.post(f"/v1/runs/{run_id}/events:batch", params={"project_id": str(project)},
                              headers=headers, json={"events": [small, large]})
    _too_large(response)
    assert await _event_count(engine, project, run_id) == 0


@pytest.mark.asyncio
async def test_oversized_artifact_is_413(engine, api):
    project, headers = await _project(engine)
    run_id, _ = await _open_run(api, project, headers)
    url = f"/v1/runs/{run_id}/artifacts"
    _too_large(await api.post(url, params={"project_id": str(project)}, headers=headers,
                              json=_artifact(MAX_ARTIFACT + 1, "big.bin")))
    accepted = await api.post(url, params={"project_id": str(project)}, headers=headers,
                              json=_artifact(1024, "small.bin"))
    assert accepted.status_code == 201, accepted.text


@pytest.mark.asyncio
async def test_run_over_64_mib_is_413_for_events_and_artifacts(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    scope = {"project_id": str(project)}
    for index in range(MAX_RUN_BYTES // MAX_ARTIFACT):
        response = await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                                  json=_artifact(MAX_ARTIFACT, f"part-{index}.bin"))
        assert response.status_code == 201, response.text
    _too_large(await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                              json=_artifact(1, "one-more.bin")))
    _too_large(await api.post(f"/v1/runs/{run_id}/events:batch", params=scope, headers=headers,
                              json={"events": [_event(run_id, stream_id, 0, {"content": "x"})]}))
    assert await _event_count(engine, project, run_id) == 0


@pytest.mark.asyncio
async def test_artifact_retries_ignore_existing_bytes_at_run_cap(engine, api):
    project, headers = await _project(engine)
    run_id, _ = await _open_run(api, project, headers)
    scope = {"project_id": str(project)}
    sent, stored = {}, {}
    for index in range(MAX_RUN_BYTES // MAX_ARTIFACT):
        name = f"a{index}.bin"
        sent[name] = _artifact(MAX_ARTIFACT, name)
        response = await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                                  json=sent[name])
        assert response.status_code == 201, response.text
        stored[name] = response.json()
    for name in ("a7.bin", "a0.bin"):
        retried = await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                                 json=sent[name])
        assert retried.status_code == 201, retried.text
        assert retried.json() == stored[name]
    _too_large(await api.post(f"/v1/runs/{run_id}/artifacts", params=scope, headers=headers,
                              json=_artifact(1, "one-more.bin")))


@pytest.mark.asyncio
async def test_event_retries_ignore_existing_bytes_at_run_cap(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    scope = {"project_id": str(project)}
    event = _event(run_id, stream_id, 0, {"content": "initial"})
    accepted = await api.post(f"/v1/runs/{run_id}/events:batch", params=scope,
                              headers=headers, json={"events": [event]})
    assert accepted.status_code == 200, accepted.text

    artifact_bytes = MAX_RUN_BYTES - 1500
    async with project_connection(engine, project) as connection:
        for index in range((artifact_bytes + MAX_ARTIFACT - 1) // MAX_ARTIFACT):
            size = min(MAX_ARTIFACT, artifact_bytes - index * MAX_ARTIFACT)
            await connection.execute(text("""
                INSERT INTO artifacts(id, project_id, run_id, name, media_type,
                                      sha256_hash, size_bytes, content)
                VALUES (:id, :project, :run, :name, 'application/octet-stream',
                        :hash, :size, decode(repeat('00', :zeros), 'hex'))
            """), {"id": new_uuid7(), "project": project, "run": run_id,
                   "name": f"part-{index}", "hash": f"{index:064x}",
                   "size": size, "zeros": size})
            # Charged as the upload route charges it: capture_bytes is the run's size.
            await connection.execute(text("""
                UPDATE runs SET capture_bytes = capture_bytes + :size WHERE id = :run
            """), {"size": size, "run": run_id})

    duplicate = await api.post(f"/v1/runs/{run_id}/events:batch", params=scope,
                               headers=headers, json={"events": [event]})
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json() == {"accepted": 0, "duplicates": 1}

    conflict = {**event, "payload": {"content": "changed"}}
    response = await api.post(f"/v1/runs/{run_id}/events:batch", params=scope,
                              headers=headers, json={"events": [conflict]})
    assert response.status_code == 409, response.text

    oversized = _event(run_id, stream_id, 1, {"content": "x" * 2000})
    _too_large(await api.post(f"/v1/runs/{run_id}/events:batch", params=scope,
                              headers=headers, json={"events": [oversized]}))


@pytest_asyncio.fixture
async def limits():
    previous = getattr(app.state, "capture_limits", None)

    def apply(**values):
        app.state.capture_limits = CaptureLimits(**values)
    yield apply
    app.state.capture_limits = previous


def _payload_bytes(event):
    return len(json.dumps(event["payload"], separators=(",", ":")).encode())


def _throttled(response):
    assert response.status_code == 429, response.text
    assert response.json()["code"] == "throttled"
    assert int(response.headers["Retry-After"]) >= 1


@contextlib.asynccontextmanager
async def _in_flight(engine, project, count):
    """Hold ``count`` capture requests open in other transactions."""
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(count):
            connection = await stack.enter_async_context(project_connection(engine, project))
            await claim_in_flight_slot(connection, project, app.state.capture_limits)
        yield


async def _post_batch(api, project, headers, run_id, stream_id, sequence, size=1000):
    event = _event(run_id, stream_id, sequence, {"content": "x" * size})
    response = await api.post(f"/v1/runs/{run_id}/events:batch", params={"project_id": str(project)},
                              headers=headers, json={"events": [event]})
    return response, _payload_bytes(event)


@pytest.mark.asyncio
async def test_open_bytes_quota_returns_429_with_retry_after(engine, api, limits):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    first, size = await _post_batch(api, project, headers, run_id, stream_id, 0)
    assert first.status_code == 200, first.text
    limits(max_open_bytes=size + size // 2)
    second, _ = await _post_batch(api, project, headers, run_id, stream_id, 1)
    _throttled(second)
    assert await _event_count(engine, project, run_id) == 1
    _throttled(await api.post(f"/v1/runs/{run_id}/artifacts", params={"project_id": str(project)},
                              headers=headers, json=_artifact(size, "over.bin")))


@pytest.mark.asyncio
async def test_concurrent_burst_never_exceeds_open_bytes_cap(engine, api, limits):
    project, headers = await _project(engine)
    runs = [await _open_run(api, project, headers) for _ in range(24)]
    _, size = await _post_batch(api, project, headers, *runs[0], 0)
    cap = 5 * size + size // 2
    limits(max_open_bytes=cap + size, max_in_flight=64)
    results = await asyncio.gather(*(_post_batch(api, project, headers, run_id, stream_id, 0)
                                     for run_id, stream_id in runs[1:]))
    statuses = [response.status_code for response, _ in results]
    assert set(statuses) <= {200, 429}, statuses
    assert statuses.count(200) == 5, statuses
    for response, _ in results:
        if response.status_code == 429:
            _throttled(response)
    async with project_connection(engine, project) as connection:
        open_bytes = (await connection.execute(text("""
            SELECT sum(capture_bytes) FROM runs WHERE project_id = :project AND capture_status = 'open'
        """), {"project": project})).scalar_one()
        stored_events = (await connection.execute(text(
            "SELECT count(*) FROM events WHERE project_id = :project"), {"project": project})).scalar_one()
    assert stored_events == 6
    assert open_bytes == 6 * size <= cap + size


@pytest.mark.asyncio
async def test_open_bytes_stay_charged_until_the_seal_completes(engine, api, limits):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    first, size = await _post_batch(api, project, headers, run_id, stream_id, 0)
    assert first.status_code == 200, first.text
    limits(max_open_bytes=size + size // 2)
    other_run, other_stream = await _open_run(api, project, headers)
    _throttled((await _post_batch(api, project, headers, other_run, other_stream, 0))[0])
    sealed = await api.post(f"/v1/runs/{run_id}:seal", params={
        "project_id": str(project), "acknowledge_incomplete": "true"}, headers=headers)
    assert sealed.status_code == 202, sealed.text
    _throttled((await _post_batch(api, project, headers, other_run, other_stream, 0))[0])
    assert await process_seal(engine, project, UUID(sealed.json()["job_id"]))
    later, _ = await _post_batch(api, project, headers, other_run, other_stream, 0)
    assert later.status_code == 200, later.text


@pytest.mark.asyncio
async def test_in_flight_cap_returns_429_until_a_slot_frees(engine, api, limits):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    limits(max_in_flight=2)
    async with _in_flight(engine, project, 2):
        _throttled((await _post_batch(api, project, headers, run_id, stream_id, 0))[0])
        _throttled(await api.post(f"/v1/runs/{run_id}/artifacts", params={"project_id": str(project)},
                                  headers=headers, json=_artifact(16, "busy.bin")))
    later, _ = await _post_batch(api, project, headers, run_id, stream_id, 0)
    assert later.status_code == 200, later.text


@pytest.mark.asyncio
async def test_one_project_overload_does_not_throttle_another(engine, api, limits):
    busy, busy_headers = await _project(engine)
    calm, calm_headers = await _project(engine)
    busy_run = await _open_run(api, busy, busy_headers)
    calm_run = await _open_run(api, calm, calm_headers)
    first, size = await _post_batch(api, busy, busy_headers, *busy_run, 0)
    assert first.status_code == 200, first.text
    limits(max_open_bytes=size + size // 2, max_in_flight=1)
    async with _in_flight(engine, busy, 1):
        _throttled((await _post_batch(api, busy, busy_headers, *busy_run, 1))[0])
        calm_response, _ = await _post_batch(api, calm, calm_headers, *calm_run, 0)
        assert calm_response.status_code == 200, calm_response.text
    _throttled((await _post_batch(api, busy, busy_headers, *busy_run, 1))[0])


def _invalid(response):
    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "invalid_request"


async def _reader_headers(engine, project):
    """Capture keys may not also read runs, so reads use a separate reader key."""
    return await _project_headers(engine, project, ("runs:read",))


async def _listed_sequences(engine, api, project, run_id):
    response = await api.get(f"/v1/projects/{project}/runs/{run_id}/events",
                             headers=await _reader_headers(engine, project))
    assert response.status_code == 200, response.text
    return [item["sequence"] for item in response.json()["items"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("payloads", [
    [{"a": "x\x00y"}],
    [{"a\x00": 1}],
    [{"a": "xy"}, {"a": "x\x00y"}],
])
async def test_nul_in_payload_is_400_and_stores_nothing(engine, api, payloads):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    events = [_event(run_id, stream_id, index, payload) for index, payload in enumerate(payloads)]
    _invalid(await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                            headers=headers, json={"events": events}))
    assert await _listed_sequences(engine, api, project, run_id) == []

    clean = [_event(run_id, stream_id, index, {"a": "xy"}) for index in range(len(payloads))]
    response = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                              headers=headers, json={"events": clean})
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == len(payloads)


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_non_finite_number_in_raw_body_is_400(engine, api, literal):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    body = json.dumps({"events": [_event(run_id, stream_id, 0, {"a": "PLACEHOLDER"})]})
    response = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                              headers={**headers, "Content-Type": "application/json"},
                              content=body.replace('"PLACEHOLDER"', literal))
    _invalid(response)
    assert await _event_count(engine, project, run_id) == 0


@pytest.mark.asyncio
async def test_other_control_characters_and_large_finite_numbers_are_stored(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    response = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch", headers=headers,
                              json={"events": [_event(run_id, stream_id, 0, {"a": "x\x01y", "b": 1.5e308})]})
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == 1


@pytest.mark.asyncio
async def test_nul_in_agent_name_is_400_and_creates_no_run(engine, api):
    project, headers = await _project(engine)
    response = await api.post(f"/v1/projects/{project}/runs", headers={
        **headers, "Idempotency-Key": str(new_uuid7())},
        json={"agent_name": "a\x00b", "adapter": "manual", "adapter_version": "1"})
    _invalid(response)
    async with project_connection(engine, project) as connection:
        assert (await connection.execute(text("SELECT count(*) FROM runs WHERE project_id = :project"),
                                         {"project": project})).scalar_one() == 0


def _lifecycle(run_id, stream_id, started_payload, completed_payload, top=None):
    events = []
    for sequence, (kind, payload) in enumerate(
            [("run.started", started_payload), ("run.completed", completed_payload)]):
        event = {**_event(run_id, stream_id, sequence, payload), "type": kind}
        if top is not None:
            event["replay_safe"] = top
        events.append(event)
    return events


async def _recording_for(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text(
            "SELECT id FROM recordings WHERE project_id = :project AND run_id = :run"),
            {"project": project, "run": UUID(str(run_id))})).scalar_one()


async def _seal_and_fetch(engine, api, project, headers, reader, run_id):
    sealed = await api.post(f"/v1/projects/{project}/runs/{run_id}:seal", headers=headers)
    assert sealed.status_code == 202, sealed.text
    assert await process_seal(engine, project, UUID(sealed.json()["job_id"]))
    recording_id = await _recording_for(engine, project, run_id)
    recording = await api.get(f"/v1/projects/{project}/recordings/{recording_id}", headers=reader)
    assert recording.status_code == 200, recording.text
    return recording.json()


async def _capture_and_seal(engine, api, started, completed, top=None):
    project, headers = await _project(engine)
    reader = await _reader_headers(engine, project)
    run_id, stream_id = await _open_run(api, project, headers)
    response = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch", headers=headers,
                              json={"events": _lifecycle(run_id, stream_id, started, completed, top)})
    assert response.status_code == 200, response.text
    recording = await _seal_and_fetch(engine, api, project, headers, reader, run_id)
    return project, reader, run_id, recording


SAFE = {"replay_safe": True, "redactions": []}


@pytest.mark.asyncio
async def test_schema_events_with_payload_replay_safe_seal_eligible(engine, api):
    *_, recording = await _capture_and_seal(engine, api, dict(SAFE), dict(SAFE))
    assert recording["capture_state"] == "sealed_complete"
    assert recording["replay_eligibility"] == "eligible"


@pytest.mark.asyncio
async def test_payload_replay_safe_false_seals_ineligible(engine, api):
    *_, recording = await _capture_and_seal(
        engine, api, {"replay_safe": False, "redactions": []}, dict(SAFE))
    assert recording["capture_state"] == "sealed_complete"
    assert recording["replay_eligibility"] == "ineligible"


@pytest.mark.asyncio
async def test_payload_flag_takes_precedence_over_top_level(engine, api):
    *_, recording = await _capture_and_seal(
        engine, api, {"replay_safe": False, "redactions": []}, dict(SAFE), top=True)
    assert recording["replay_eligibility"] == "ineligible"


@pytest.mark.asyncio
async def test_server_redaction_makes_recording_ineligible(engine, api):
    project, reader, run_id, recording = await _capture_and_seal(
        engine, api, {**SAFE, "api_key": "sk-test"}, dict(SAFE), top=True)
    assert recording["replay_eligibility"] == "ineligible"
    listed = await api.get(f"/v1/projects/{project}/runs/{run_id}/events", headers=reader)
    assert listed.status_code == 200, listed.text
    started = next(item for item in listed.json()["items"] if item["type"] == "run.started")
    # The published Event schema carries the flag in the payload, not at the top level.
    assert "replay_safe" not in started
    assert started["payload"]["replay_safe"] is False
    async with project_connection(engine, project) as connection:
        stored = (await connection.execute(text(
            "SELECT replay_safe FROM events WHERE project_id = :project AND event_id = :event"),
            {"project": project, "event": UUID(started["event_id"])})).scalar_one()
    assert stored is False
    assert "/api_key" in started["payload"]["redactions"]
    assert started["payload"]["api_key"] == "[REDACTED]"


@pytest.mark.asyncio
async def test_legacy_top_level_replay_safe_is_still_honoured(engine, api):
    *_, recording = await _capture_and_seal(engine, api, {}, {}, top=True)
    assert recording["replay_eligibility"] == "eligible"
    *_, unflagged = await _capture_and_seal(engine, api, {}, {})
    assert unflagged["replay_eligibility"] == "ineligible"


@pytest.mark.asyncio
async def test_sdk_capture_without_redactions_seals_eligible(engine, api, monkeypatch):
    project, headers = await _project(engine)
    reader = await _reader_headers(engine, project)
    token = headers["Authorization"].removeprefix("Bearer ")
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())

    def upload(endpoint):
        with AnvilClient(endpoint, token, project_id=str(project)) as sdk:
            with sdk.run("eligible-agent") as run:
                pass
            sdk.flush(timeout=10)
            assert not sdk.status.incomplete, sdk.status
        return run.run_id

    with LiveServer(app) as endpoint:
        run_id = await asyncio.to_thread(upload, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    listed = await api.get(f"/v1/projects/{project}/runs/{run_id}/events", headers=reader)
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert [item["type"] for item in items] == ["run.started", "run.completed"]
    assert all(item["payload"].get("redactions") in (None, []) for item in items)
    recording = await _seal_and_fetch(engine, api, project, headers, reader, run_id)
    assert recording["capture_state"] == "sealed_complete"
    assert recording["replay_eligibility"] == "eligible"


@pytest.mark.asyncio
async def test_nul_in_artifact_name_is_400_and_stores_nothing(engine, api):
    project, headers = await _project(engine)
    run_id, _ = await _open_run(api, project, headers)
    _invalid(await api.post(f"/v1/projects/{project}/runs/{run_id}/artifacts", headers=headers,
                            json=_artifact(16, "log\x00.txt")))
    async with project_connection(engine, project) as connection:
        assert (await connection.execute(text(
            "SELECT count(*) FROM artifacts WHERE project_id = :project AND run_id = :run"),
            {"project": project, "run": run_id})).scalar_one() == 0


def _importable_archive(project, run_id=None, stream_id=None, event_id=None):
    """A valid, eligible archive for `project`, optionally reusing given identifiers."""
    import hashlib
    from anvil_server.bundles import export_bundle
    from anvil_server.events import Event
    from anvil_server.sealing import seal
    run_id, stream_id, event_id = (run_id or new_uuid7(), stream_id or new_uuid7(),
                                   event_id or new_uuid7())
    event = Event(schema_version="1", event_id=event_id, run_id=run_id, stream_id=stream_id,
                  sequence=0, type="run.completed", occurred_at=datetime.now(timezone.utc),
                  payload={"outcome": "succeeded"}, replay_safe=True)
    summary = [{"event_id": str(event_id), "stream_id": str(stream_id), "sequence": 0,
                "type": "run.completed", "parent_event_ids": [], "invocation_id": None,
                "replay_safe": True}]
    manifest = seal(str(run_id), str(project), summary,
                    [{"stream_id": str(stream_id), "terminal": True}], [])
    manifest["artifacts"] = []
    recording = {"schema_version": "1", "run_id": str(run_id), "manifest": manifest,
                 "events": [event.model_dump(mode="json")]}
    recording["manifest_sha256"] = hashlib.sha256(json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    recording["events_sha256"] = hashlib.sha256(json.dumps(
        recording["events"], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()
    return {"archive_base64": base64.b64encode(
        export_bundle(str(new_uuid7()), {}, recording)).decode()}


async def _stored_in_a(engine, api):
    """Project A with one stored event; returns its ids and a reader for A."""
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    event = _event(run_id, stream_id, 0, {"role": "user", "content": "from A"})
    stored = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                            headers=headers, json={"events": [event]})
    assert stored.status_code == 200, stored.text
    return project, run_id, stream_id, event


async def _a_is_unchanged(engine, api, project, run_id, event):
    response = await api.get(f"/v1/projects/{project}/runs/{run_id}/events",
                             headers=await _reader_headers(engine, project))
    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert (item["event_id"], item["payload"]["content"]) == (event["event_id"], "from A")


@pytest.mark.asyncio
async def test_reusing_another_projects_event_id_is_a_conflict(engine, api):
    project_a, run_a, _, event = await _stored_in_a(engine, api)
    project_b, headers_b = await _project(engine)
    run_b, stream_b = await _open_run(api, project_b, headers_b)
    reused = {**_event(run_b, stream_b, 0, {"role": "user", "content": "from B"}),
              "event_id": event["event_id"]}
    response = await api.post(f"/v1/projects/{project_b}/runs/{run_b}/events:batch",
                              headers=headers_b, json={"events": [reused]})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"
    fresh = await api.post(f"/v1/projects/{project_b}/runs/{run_b}/events:batch",
                           headers=headers_b,
                           json={"events": [{**reused, "event_id": str(new_uuid7())}]})
    assert fresh.status_code == 200, fresh.text
    await _a_is_unchanged(engine, api, project_a, run_a, event)


@pytest.mark.asyncio
async def test_reusing_an_event_id_in_another_run_of_the_project_is_a_conflict(engine, api):
    project, run_a, _, event = await _stored_in_a(engine, api)
    headers = (await _project_headers(engine, project))
    run_b, stream_b = await _open_run(api, project, headers)
    reused = {**_event(run_b, stream_b, 0, {"role": "user", "content": "again"}),
              "event_id": event["event_id"]}
    response = await api.post(f"/v1/projects/{project}/runs/{run_b}/events:batch",
                              headers=headers, json={"events": [reused]})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", ["run_id", "stream_id", "event_id"])
async def test_importing_another_projects_identifier_is_a_conflict(engine, api, reused):
    project_a, run_a, stream_a, event = await _stored_in_a(engine, api)
    project_b, _ = await _project(engine)
    importer = await _project_headers(engine, project_b, ("replay:write",))
    identifiers = {"run_id": UUID(run_a), "stream_id": UUID(stream_a),
                   "event_id": UUID(event["event_id"])}
    response = await api.post(f"/v1/projects/{project_b}/imports:verified", headers=importer,
                              json=_importable_archive(project_b, **{reused: identifiers[reused]}))
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"
    fresh = await api.post(f"/v1/projects/{project_b}/imports:verified", headers=importer,
                           json=_importable_archive(project_b))
    assert fresh.status_code == 201, fresh.text
    await _a_is_unchanged(engine, api, project_a, run_a, event)


@pytest.mark.asyncio
async def test_run_started_ahead_of_the_server_clock_still_seals(engine, api):
    from datetime import timedelta
    from anvil_server.worker import work_once
    project, headers = await _project(engine)
    started_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    opened = await api.post(f"/v1/projects/{project}/runs", headers={
        **headers, "Idempotency-Key": str(new_uuid7())},
        json={"agent_name": "agent", "adapter": "manual", "adapter_version": "1",
              "started_at": started_at.isoformat()})
    assert opened.status_code == 201, opened.text
    run_id, stream_id = opened.json()["id"], opened.json()["stream_id"]
    events = [
        {**_event(run_id, stream_id, 0, {"agent_name": "agent", "adapter": "manual",
                                         "adapter_version": "1"}), "type": "run.started"},
        {**_event(run_id, stream_id, 1, {"outcome": "succeeded"}), "type": "run.completed"},
    ]
    stored = await api.post(f"/v1/projects/{project}/runs/{run_id}/events:batch",
                            headers={**headers, "Idempotency-Key": str(new_uuid7())},
                            json={"events": events})
    assert stored.status_code == 200, stored.text
    sealed = await api.post(f"/v1/runs/{run_id}:seal", params={"project_id": str(project)},
                            headers=headers)
    assert sealed.status_code == 202, sealed.text
    assert await work_once(engine, project)
    reader = await _reader_headers(engine, project)
    run = await api.get(f"/v1/runs/{run_id}", params={"project_id": str(project)}, headers=reader)
    assert run.status_code == 200, run.text
    assert run.json()["capture_state"] == "sealed_complete"
    assert datetime.fromisoformat(run.json()["started_at"]) == started_at
    assert datetime.fromisoformat(run.json()["ended_at"]) >= started_at
    async with project_connection(engine, project) as connection:
        job = (await connection.execute(text(
            "SELECT status FROM jobs WHERE project_id = :project AND id = :job"),
            {"project": project, "job": UUID(sealed.json()["job_id"])})).scalar_one()
    assert job == "succeeded"


@pytest.mark.asyncio
async def test_the_open_bytes_check_is_served_by_an_index(engine):
    from anvil_server.quota import OPEN_BYTES_SQL

    async with project_connection(engine, PROJECT) as connection:
        # With sequential scans priced out, the plan avoids one only if an index serves the query.
        await connection.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await connection.execute(
            text("EXPLAIN " + OPEN_BYTES_SQL), {"project": PROJECT})).scalars())
        served = "Seq Scan on runs" not in plan and "runs_unsealed_capture_bytes" in plan
        diagnosis = "" if served else await _planner_diagnosis(connection, OPEN_BYTES_SQL)
    assert "Seq Scan on runs" not in plan, plan + diagnosis
    assert "runs_unsealed_capture_bytes" in plan, plan + diagnosis


@pytest.mark.asyncio
async def test_no_index_on_runs_covers_capture_bytes(engine):
    # Every charge updates capture_bytes. While an index covers it (as
    # runs_unsealed_capture_bytes' INCLUDE did), no charge is a HOT update: each
    # adds an entry to every runs index, and the partial index bloats until it
    # costs more than a full scan of runs_id_project_id_key (#529).
    async with project_connection(engine, PROJECT) as connection:
        covering = (await connection.execute(text("""
            SELECT index.indexrelid::regclass::text FROM pg_index AS index
            JOIN pg_attribute AS attribute ON attribute.attrelid = index.indrelid
             AND attribute.attname = 'capture_bytes'
            WHERE index.indrelid = 'runs'::regclass
              AND (attribute.attnum = ANY (index.indkey)
                   OR pg_get_expr(index.indexprs, index.indrelid) LIKE '%capture_bytes%'
                   OR pg_get_expr(index.indpred, index.indrelid) LIKE '%capture_bytes%')
        """))).scalars().all()
    assert covering == []


async def _planner_diagnosis(connection, sql):
    """The executed plan and the runs statistics the planner priced it with (#529).

    pg_stats hides tables under row-level security from the runtime role, so
    the column statistics are not shown.
    """
    analyzed = "\n".join((await connection.execute(
        text("EXPLAIN (ANALYZE, BUFFERS, SETTINGS) " + sql), {"project": PROJECT})).scalars())
    table = (await connection.execute(text(
        "SELECT * FROM pg_stat_user_tables WHERE relname = 'runs'"))).mappings().one()
    # The planner reads an index's size from its file and its tuple density from
    # relpages and reltuples, which only VACUUM and ANALYZE refresh.
    sizes = (await connection.execute(text("""
        SELECT relname, pg_relation_size(oid) / current_setting('block_size')::int AS pages,
               relpages, reltuples, relallvisible FROM pg_class
        WHERE oid = 'runs'::regclass
           OR oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = 'runs'::regclass)
        ORDER BY relname
    """))).mappings().all()
    return "\n".join([
        "", "EXPLAIN (ANALYZE, BUFFERS, SETTINGS):", analyzed,
        f"pg_stat_user_tables runs: {dict(table)}",
        "pg_class: " + "; ".join(str(dict(row)) for row in sizes),
    ])


def _same_bytes(name="shot.png", contents=b"identical artifact bytes"):
    return {"name": name, "content_type": "image/png",
            "content_base64": base64.b64encode(contents).decode()}


@pytest.mark.asyncio
async def test_the_same_artifact_bytes_attach_to_two_runs(engine, api):
    project, headers = await _project(engine)
    first_run, _ = await _open_run(api, project, headers)
    second_run, _ = await _open_run(api, project, headers)
    first = await api.post(f"/v1/projects/{project}/runs/{first_run}/artifacts",
                           headers=headers, json=_same_bytes())
    second = await api.post(f"/v1/projects/{project}/runs/{second_run}/artifacts",
                            headers=headers, json=_same_bytes())
    assert (first.status_code, second.status_code) == (201, 201), (first.text, second.text)
    assert first.json()["id"] != second.json()["id"]
    assert (first.json()["run_id"], second.json()["run_id"]) == (first_run, second_run)


@pytest.mark.asyncio
async def test_a_repeated_identical_upload_to_one_run_is_idempotent(engine, api):
    project, headers = await _project(engine)
    run_id, _ = await _open_run(api, project, headers)
    url = f"/v1/projects/{project}/runs/{run_id}/artifacts"
    first = await api.post(url, headers=headers, json=_same_bytes())
    again = await api.post(url, headers=headers, json=_same_bytes())
    assert (first.status_code, again.status_code) == (201, 201), (first.text, again.text)
    assert again.json()["id"] == first.json()["id"]
    async with project_connection(engine, project) as connection:
        assert (await connection.execute(text(
            "SELECT count(*) FROM artifacts WHERE project_id = :project AND run_id = :run"),
            {"project": project, "run": run_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_concurrent_uploads_of_the_same_bytes_to_two_runs_both_succeed(engine, api):
    project, headers = await _project(engine)
    for trial in range(5):
        runs = [(await _open_run(api, project, headers))[0] for _ in range(2)]
        contents = f"concurrent bytes {trial}".encode()
        responses = await asyncio.gather(*(
            api.post(f"/v1/projects/{project}/runs/{run_id}/artifacts", headers=headers,
                     json=_same_bytes(contents=contents)) for run_id in runs))
        assert [response.status_code for response in responses] == [201, 201], \
            [response.text for response in responses]


def _batch(run_id, stream_id, sequences, content="x" * 1000):
    return [Event(**_event(run_id, stream_id, sequence, {"content": f"{content}{sequence}"}))
            for sequence in sequences]


@contextlib.contextmanager
def _statements(engine):
    from sqlalchemy import event as sqlalchemy_event

    seen = []

    def count(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", count)


async def _stored_sequences(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("""
            SELECT sequence FROM events WHERE project_id = :project AND run_id = :run ORDER BY sequence
        """), {"project": project, "run": run_id})).scalars().all()


@pytest.mark.asyncio
async def test_a_500_event_batch_is_stored_with_a_constant_number_of_statements(engine):
    project, _ = await _project(engine)
    run_id, stream_id = await create_run(engine, project)

    with _statements(engine) as seen:
        result = await accept_batch(engine, project, run_id, stream_id, _batch(run_id, stream_id, range(500)),
                                    CaptureLimits())

    assert result == {"accepted": 500, "duplicates": 0}
    assert len(seen) <= 20, seen
    assert await _stored_sequences(engine, project, run_id) == list(range(500))


@pytest.mark.asyncio
async def test_a_batch_of_stored_and_new_events_counts_each(engine):
    project, _ = await _project(engine)
    run_id, stream_id = await create_run(engine, project)
    first = _batch(run_id, stream_id, range(250))
    assert await accept_batch(engine, project, run_id, stream_id, first) == {"accepted": 250, "duplicates": 0}

    mixed = first + _batch(run_id, stream_id, range(250, 500))

    assert await accept_batch(engine, project, run_id, stream_id, mixed) == {"accepted": 250, "duplicates": 250}
    assert await _stored_sequences(engine, project, run_id) == list(range(500))


@pytest.mark.asyncio
async def test_a_changed_resend_stores_nothing_from_its_batch(engine):
    from anvil_server.events import Conflict

    project, _ = await _project(engine)
    run_id, stream_id = await create_run(engine, project)
    first = _batch(run_id, stream_id, range(3))
    await accept_batch(engine, project, run_id, stream_id, first)
    changed = first[2].model_copy(update={"payload": {"content": "changed"}})

    with pytest.raises(Conflict):
        await accept_batch(engine, project, run_id, stream_id,
                           _batch(run_id, stream_id, range(3, 6)) + [changed])

    assert await _stored_sequences(engine, project, run_id) == [0, 1, 2]


@pytest.mark.asyncio
async def test_at_the_run_cap_a_new_event_is_too_large_and_a_resend_is_a_duplicate(engine, api):
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    scope = {"project_id": str(project)}
    stored = _event(run_id, stream_id, 0, {"content": "stored"})
    accepted = await api.post(f"/v1/runs/{run_id}/events:batch", params=scope, headers=headers,
                              json={"events": [stored]})
    assert accepted.status_code == 200, accepted.text
    async with project_connection(engine, project) as connection:
        await connection.execute(text("UPDATE runs SET capture_bytes = :cap WHERE id = :run"),
                                 {"cap": MAX_RUN_BYTES, "run": run_id})

    _too_large(await api.post(f"/v1/runs/{run_id}/events:batch", params=scope, headers=headers,
                              json={"events": [_event(run_id, stream_id, 1, {"content": "x"})]}))
    resent = await api.post(f"/v1/runs/{run_id}/events:batch", params=scope, headers=headers,
                            json={"events": [stored]})
    assert resent.status_code == 200, resent.text
    assert resent.json() == {"accepted": 0, "duplicates": 1}


class _OlderSdk:
    """A drain from an SDK that predates delivery reports: same batches, no ``delivery=spool``."""

    def __init__(self, inner):
        self.inner, self.stripped = inner, 0

    def post(self, path, body, idempotency_key, timeout):
        if path.split("?")[0].endswith("events:batch") and "&delivery=spool" in path:
            self.stripped += 1
            path = path.replace("&delivery=spool", "")
        return self.inner.post(path, body, idempotency_key, timeout)


async def _recovered_outage(engine, monkeypatch, tmp_path, *, outage=True, lose=(), older_sdk=False):
    """Capture through an outage into a spool, drain it, seal; return the recording and gap report.

    ``lose`` names spooled messages whose records are damaged before the
    drain, so the drain delivers the rest of the stream over the hole.
    """
    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    directory = tmp_path / "spool"

    def wait_for(condition):
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, "condition not reached"
            time.sleep(0.005)

    def capture_and_close(endpoint):
        transport = OutageTransport(HTTPTransport(endpoint, capture))
        sdk = AnvilClient(project_id=str(PROJECT), transport=transport,
                          redaction=RedactionPolicy(allow=("/content",)),
                          exporter=ExporterConfig(max_attempts=1, max_retry_delay=0.05),
                          spool=SpoolConfig(directory=directory))
        with sdk.run("recovery-agent") as run:
            sdk.flush(timeout=10)
            if outage:
                transport.refusals = [Response(503, {}, b"")] * 1000
            for index in range(3):
                run.message("user", f"during outage {index}")
                if outage:
                    wait_for(lambda: sdk.spool.status.records == index + 1)
        if outage:
            wait_for(lambda: sdk.spool.status.records == 4)
            with pytest.raises(CaptureIncomplete):
                sdk.close(timeout=0.2)
        else:
            sdk.close(timeout=10)
        return run.run_id

    def drain(endpoint):
        for path in sorted(directory.iterdir()):
            if any(f'"during outage {index}"'.encode() in path.read_bytes() for index in lose):
                path.write_bytes(path.read_bytes()[:-1])  # A write that did not finish.
        transport = HTTPTransport(endpoint, capture)
        if older_sdk:
            transport = _OlderSdk(transport)
        accepted = Spool(SpoolConfig(directory=directory)).drain(transport, project_id=str(PROJECT))
        # The stand-in really removed what this SDK reports (docs/learnings).
        assert not older_sdk or transport.stripped >= 1
        return accepted

    with LiveServer(app) as endpoint:
        run_id = await asyncio.to_thread(capture_and_close, endpoint)
        accepted = await asyncio.to_thread(drain, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sealed = await client.post(f"/v1/runs/{run_id}:seal", headers={"Authorization": f"Bearer {capture}"},
                                   params={"project_id": str(PROJECT), "acknowledge_incomplete": "true"})
        assert sealed.status_code == 202, sealed.text
        assert await process_seal(engine, PROJECT, UUID(sealed.json()["job_id"]))
        recording_id = await _recording_for(engine, PROJECT, run_id)
        recording = await client.get(f"/v1/recordings/{recording_id}", params={"project_id": str(PROJECT)},
                                     headers={"Authorization": f"Bearer {reader}"})
        gaps = await client.get(f"/v1/runs/{run_id}/capture-gaps", params={"project_id": str(PROJECT)},
                                headers={"Authorization": f"Bearer {reader}"})
    assert recording.status_code == 200, recording.text
    assert gaps.status_code == 200, gaps.text
    assert gaps.json()["next_cursor"] is None
    async with project_connection(engine, PROJECT) as connection:
        stored = (await connection.execute(text("""
            SELECT event_type, payload->>'content' AS content FROM events
            WHERE run_id = :run AND project_id = :project ORDER BY stream_id, sequence
        """), {"run": UUID(run_id), "project": PROJECT})).all()
    return accepted, recording.json(), gaps.json()["items"], [tuple(row) for row in stored]


def _the_outage_gap(gaps):
    [gap] = gaps
    # The three messages, and run.completed when its own send failed before close().
    assert gap["reason"] == "exporter_failure" and gap["expected_count"] in (3, 4)
    return gap


@pytest.mark.asyncio
async def test_a_fully_drained_outage_stays_incomplete_and_reports_its_recovery_evidence(
        engine, monkeypatch, tmp_path):
    # Issue #514, option B: the gap is never resolved; recovery is reported beside it.
    accepted, recording, gaps, stored = await _recovered_outage(engine, monkeypatch, tmp_path)
    assert accepted == 5
    assert (recording["capture_state"], recording["replay_eligibility"]) == ("sealed_incomplete", "ineligible")
    assert [kind for kind, _ in stored] == [
        "run.started", "message.created", "message.created", "message.created", "run.completed",
        "capture.gap"]
    gap = _the_outage_gap(gaps)
    # Three lost messages and the run.completed spooled at close: evidence
    # that counts every drained event of the stream, not proof of which.
    assert gap["recovery_evidence_events"] == 4 >= gap["expected_count"]
    assert gap["sequence"] == 5


@pytest.mark.asyncio
async def test_a_partly_drained_outage_reports_only_what_was_stored(engine, monkeypatch, tmp_path):
    accepted, recording, gaps, stored = await _recovered_outage(engine, monkeypatch, tmp_path, lose=(1, 2))
    assert accepted == 3
    assert (recording["capture_state"], recording["replay_eligibility"]) == ("sealed_incomplete", "ineligible")
    assert [content for kind, content in stored if kind == "message.created"] == ["during outage 0"]
    gap = _the_outage_gap(gaps)
    # The drain renumbered over the hole; the gap stays and the evidence
    # falls short of what was reported lost.
    assert gap["recovery_evidence_events"] == 2 < gap["expected_count"]


@pytest.mark.asyncio
async def test_a_run_without_an_outage_has_no_gap_and_nothing_delivered_from_a_spool(
        engine, monkeypatch, tmp_path):
    accepted, recording, gaps, stored = await _recovered_outage(engine, monkeypatch, tmp_path, outage=False)
    assert accepted == 0
    # Sealed with acknowledge_incomplete, which never makes a complete run incomplete.
    assert recording["capture_state"] == "sealed_complete"
    assert gaps == []
    assert "capture.gap" not in [kind for kind, _ in stored]


@pytest.mark.asyncio
async def test_a_drain_from_an_older_sdk_reports_no_recovery_and_seals_the_same(
        engine, monkeypatch, tmp_path):
    accepted, recording, gaps, stored = await _recovered_outage(engine, monkeypatch, tmp_path, older_sdk=True)
    assert accepted == 5
    assert (recording["capture_state"], recording["replay_eligibility"]) == ("sealed_incomplete", "ineligible")
    assert len(stored) == 6
    assert _the_outage_gap(gaps)["recovery_evidence_events"] == 0


@pytest.mark.asyncio
async def test_a_spool_delivery_report_is_evidence_only_and_cannot_change_a_seal(engine, api):
    project, headers = await _project(engine)
    reader = await _reader_headers(engine, project)
    run_id, stream_id = await _open_run(api, project, headers)
    started, completed = _lifecycle(run_id, stream_id, dict(SAFE), dict(SAFE))
    gap = {**_event(run_id, stream_id, 1, {"after_sequence": 0, "reason": "exporter_failure",
                                           "expected_count": 1, "redactions": [], "replay_safe": False}),
           "type": "capture.gap"}
    batches = [([started], "spool"), ([gap], "spool"), ([{**completed, "sequence": 2}], "carrier-pigeon")]
    for events, delivery in batches:
        response = await api.post(f"/v1/runs/{run_id}/events:batch", headers=headers,
                                  params={"project_id": str(project), "delivery": delivery},
                                  json={"events": events})
        assert response.status_code == 200, response.text
    # A drain that re-sends a stored event does not change how it was delivered.
    again = await api.post(f"/v1/runs/{run_id}/events:batch", headers=headers,
                           params={"project_id": str(project), "delivery": "spool"},
                           json={"events": [{**completed, "sequence": 2}]})
    assert again.json() == {"accepted": 0, "duplicates": 1}
    listed = await api.get(f"/v1/runs/{run_id}/capture-gaps", headers=reader,
                           params={"project_id": str(project), "limit": 1})
    assert listed.status_code == 200, listed.text
    assert [item["recovery_evidence_events"] for item in listed.json()["items"]] == [1]
    assert listed.json()["next_cursor"] is None
    # Without acknowledging the gap the seal fails closed, whatever the report says.
    sealed = await api.post(f"/v1/projects/{project}/runs/{run_id}:seal", headers=headers)
    assert sealed.status_code == 202, sealed.text
    await process_seal(engine, project, UUID(sealed.json()["job_id"]))
    async with project_connection(engine, project) as connection:
        status = (await connection.execute(text(
            "SELECT capture_status FROM runs WHERE id = :run AND project_id = :project"),
            {"run": UUID(run_id), "project": project})).scalar_one()
    assert status != "sealed_complete"


async def _run_with_gaps(engine, api, count):
    """A run whose one stream holds run.started and then `count` capture gaps."""
    project, headers = await _project(engine)
    run_id, stream_id = await _open_run(api, project, headers)
    started = {**_event(run_id, stream_id, 0, dict(SAFE)), "type": "run.started"}
    gaps = [{**_event(run_id, stream_id, sequence, {
        "after_sequence": sequence - 1, "reason": "exporter_failure", "expected_count": 1,
        "redactions": [], "replay_safe": False}), "type": "capture.gap"}
        for sequence in range(1, count + 1)]
    response = await api.post(f"/v1/runs/{run_id}/events:batch", headers=headers,
                              params={"project_id": str(project)}, json={"events": [started, *gaps]})
    assert response.status_code == 200, response.text
    return project, run_id, [gap["event_id"] for gap in gaps]


@pytest.mark.asyncio
async def test_capture_gaps_follow_the_cursor_across_pages(engine, api):
    # Review of #528: the cursor is followed, not just issued.
    project, run_id, gap_ids = await _run_with_gaps(engine, api, 5)
    reader = await _reader_headers(engine, project)
    for path, params in ((f"/v1/runs/{run_id}/capture-gaps", {"project_id": str(project)}),
                         (f"/v1/projects/{project}/runs/{run_id}/capture-gaps", {})):
        pages, cursor = [], None
        while True:
            response = await api.get(path, headers=reader, params={
                **params, "limit": 2, **({"cursor": cursor} if cursor else {})})
            assert response.status_code == 200, response.text
            pages.append([(item["event_id"], item["sequence"]) for item in response.json()["items"]])
            cursor = response.json()["next_cursor"]
            if cursor is None:
                break
            assert len(pages) < 5, "the cursor never ends"
        assert [len(page) for page in pages] == [2, 2, 1]
        assert [item for page in pages for item in page] == list(zip(gap_ids, range(1, 6)))
    # A cursor is bound to its run.
    _, other_run, _ = await _run_with_gaps(engine, api, 1)
    first = await api.get(f"/v1/runs/{run_id}/capture-gaps", headers=reader,
                          params={"project_id": str(project), "limit": 2})
    foreign = await api.get(f"/v1/runs/{other_run}/capture-gaps", headers=reader,
                            params={"project_id": str(project), "cursor": first.json()["next_cursor"]})
    assert foreign.status_code == 400, foreign.text
    assert foreign.json()["code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_capture_gaps_are_isolated_by_project(engine, api):
    # Review of #528: another project's key or project_id never reads the gaps,
    # and answers as the run's event listing does.
    project, run_id, _ = await _run_with_gaps(engine, api, 2)
    other, _ = await _project(engine)
    other_reader = await _reader_headers(engine, other)
    own = await api.get(f"/v1/runs/{run_id}/capture-gaps", headers=await _reader_headers(engine, project),
                        params={"project_id": str(project)})
    assert len(own.json()["items"]) == 2
    attempts = [
        # Another project's key, naming the run's project.
        (f"/v1/runs/{run_id}/capture-gaps", f"/v1/runs/{run_id}/events", {"project_id": str(project)}),
        (f"/v1/projects/{project}/runs/{run_id}/capture-gaps", f"/v1/projects/{project}/runs/{run_id}/events", {}),
        # Another project's key and project_id, naming this run.
        (f"/v1/runs/{run_id}/capture-gaps", f"/v1/runs/{run_id}/events", {"project_id": str(other)}),
        (f"/v1/projects/{other}/runs/{run_id}/capture-gaps", f"/v1/projects/{other}/runs/{run_id}/events", {}),
    ]
    for gaps_path, events_path, params in attempts:
        gaps = await api.get(gaps_path, headers=other_reader, params=params)
        events = await api.get(events_path, headers=other_reader, params=params)
        assert gaps.status_code == events.status_code, (gaps_path, gaps.text, events.text)
        if gaps.status_code == 200:
            assert gaps.json()["items"] == []
        else:
            assert gaps.status_code in (401, 403, 404), gaps.text
            assert "items" not in gaps.json()
    # A key for the run's project but without runs:read is refused.
    writer = await _project_headers(engine, project)
    refused = await api.get(f"/v1/runs/{run_id}/capture-gaps", headers=writer,
                            params={"project_id": str(project)})
    assert refused.status_code == 403, refused.text
    missing = await api.get(f"/v1/runs/{run_id}/capture-gaps", headers=other_reader)
    assert missing.status_code == 400, missing.text
