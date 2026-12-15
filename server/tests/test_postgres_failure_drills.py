"""Database-outage and high-load drills against a real API and PostgreSQL.

The outage drill stops and restarts PostgreSQL itself, so it runs only when
ANVIL_DRILL_DATABASE_STOP and ANVIL_DRILL_DATABASE_START name the commands that
do so, and never alongside other tests that share the database.
"""

import asyncio
import os
import time
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.database import project_connection
from anvil_server.identifiers import new_uuid7
from failure_drills import drill, drive_capture_load, start_database, stop_database
from test_postgres_capture import CURSOR_SECRET, LiveServer, _project
from test_postgres_integration import engine  # noqa: F401


@pytest.fixture
def live_api(monkeypatch):
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())
    return monkeypatch


async def _open_run(client, project):
    response = await client.post(f"/projects/{project}/runs", headers={"Idempotency-Key": str(new_uuid7())},
                                 json={"agent_name": "drill", "adapter": "manual", "adapter_version": "1"})
    assert response.status_code == 201, response.text
    return response.json()["id"], response.json()["stream_id"]


def _batch(run_id, stream_id, first, count):
    return {"events": [{"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run_id,
                        "stream_id": stream_id, "sequence": sequence, "type": "message.created",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "payload": {"role": "assistant", "content": f"event {sequence}"}}
                       for sequence in range(first, first + count)]}


async def _stored(engine, project, run_id):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("""
            SELECT (SELECT count(*) FROM events WHERE project_id = :project AND run_id = :run),
                   (SELECT capture_status FROM runs WHERE project_id = :project AND id = :run),
                   (SELECT count(*) FROM recordings WHERE project_id = :project AND run_id = :run)
        """), {"project": project, "run": run_id})).one()


async def _outcome(request):
    """The status and problem code of a response, or the transport error instead of one."""
    try:
        response = await request
    except httpx.TransportError as error:
        return {"status": None, "error": type(error).__name__}
    body = response.json() if response.headers.get("content-type", "").endswith("json") else {}
    return {"status": response.status_code, "code": body.get("code")}


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("ANVIL_DRILL_DATABASE_STOP"),
                    reason="set ANVIL_DRILL_DATABASE_STOP and ANVIL_DRILL_DATABASE_START")
async def test_database_outage_fails_explicitly_and_recovers(engine, live_api, request):
    project, headers = await _project(engine)
    with drill("database_outage", request.node) as evidence, LiveServer(app) as endpoint:
        async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=30) as client:
            run_id, stream_id = await _open_run(client, project)
            ingest = f"/projects/{project}/runs/{run_id}/events:batch"
            assert (await client.post(ingest, json=_batch(run_id, stream_id, 0, 10))).status_code == 200
            pending = _batch(run_id, stream_id, 10, 10)

            stop_database()
            try:
                during = {"ingest": await _outcome(client.post(ingest, json=pending)),
                          "seal": await _outcome(client.post(f"/projects/{project}/runs/{run_id}:seal")),
                          "ready": await _outcome(client.get("/health/ready"))}
                evidence["during_outage"] = during
            finally:
                restarted = time.monotonic()
                start_database()

            for _ in range(120):
                retried = await client.post(ingest, json=pending)
                if retried.status_code == 200:
                    break
                await asyncio.sleep(0.5)
            evidence["restart_to_accepted_seconds"] = round(time.monotonic() - restarted, 3)
            evidence["retry"] = {"status": retried.status_code, "body": retried.json()}

        assert during["ingest"] == {"status": 503, "code": "not_ready"}, during
        assert during["seal"] == {"status": 503, "code": "not_ready"}, during
        assert during["ready"] == {"status": 503, "code": "not_ready"}, during
        # The retry stores the batch once: nothing reached the database during the outage.
        assert retried.json() == {"accepted": 10, "duplicates": 0}
        events, capture, recordings = await _stored(engine, project, run_id)
        evidence["after_recovery"] = {"events": events, "capture_status": capture, "recordings": recordings}
        assert (events, capture, recordings) == (20, "open", 0)


@pytest.mark.asyncio
async def test_capture_overload_throttles_with_retry_after_and_bounded_memory(engine, live_api, request):
    project, headers = await _project(engine)
    # 5,000 events/s from eight lanes against one capture slot. A fast host
    # serves 1,000 events/s without two batches ever overlapping, so only a
    # rate above what one API process can serve makes the overload certain.
    # The server must refuse the excess with 429 and Retry-After, not queue it.
    live_api.setenv("ANVIL_CAPTURE_MAX_IN_FLIGHT", "1")
    with drill("high_load", request.node) as evidence, LiveServer(app) as endpoint:
        async with httpx.AsyncClient(base_url=endpoint, headers=headers, timeout=60,
                                     limits=httpx.Limits(max_connections=9)) as client:
            before = _resident_bytes()
            load = await drive_capture_load(client, str(project), rate=5000, seconds=2, lanes=8)
        rss = load.pop("server_rss_bytes")
        evidence.update({key: load[key] for key in (
            "target_events_per_second", "scheduled_seconds", "lanes", "batches", "accepted",
            "throttled", "retry_after_seconds", "elapsed_seconds", "achieved_events_per_second")})
        evidence["latency_from_due_ms"] = {key: load["latency_from_due_ms"][key] for key in ("p50", "p95", "max")}
        evidence["process_rss_bytes"] = {"before": before, "max": rss["max"]}

        assert load["throttled"] > 0
        assert load["retry_after_seconds"] and all(int(value) >= 1 for value in load["retry_after_seconds"])
        assert load["accepted"] == load["batches"] * 100 == 10_000
        async with project_connection(engine, project) as connection:
            assert (await connection.execute(text("SELECT count(*) FROM events WHERE project_id = :project"),
                                             {"project": project})).scalar_one() == 10_000
        # A ceiling, not a proof of boundedness over hours: the process running
        # the client and the server grows by less than 64 MiB under 20 MB of load.
        assert rss["max"] - before < 64 * 1024 * 1024, rss


def _resident_bytes():
    return next(int(line.split()[1]) * 1024 for line in open("/proc/self/status")
                if line.startswith("VmRSS:"))
