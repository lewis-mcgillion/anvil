"""seal_run against a scripted connection, so its statements and decisions are
checked without PostgreSQL. The Postgres suite covers the same paths end to end."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID

import pytest

from anvil_server import capture
from anvil_server.capture import CaptureConflict, seal_run
from anvil_server.sealing import IncompleteCapture

PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")
OTHER_STREAM = UUID("0199b167-0000-7000-8000-000000000032")
RECORDING = UUID("0199b167-0000-7000-8000-000000000071")
ARTIFACT = UUID("0199b167-0000-7000-8000-000000000081")
JOB = UUID("0199b167-0000-7000-8000-000000000091")
LEASE = UUID("0199b167-0000-7000-8000-0000000000a1")
OCCURRED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def flat(sql):
    return " ".join(sql.split())


SET_PROJECT = flat("SELECT set_config('anvil.project_id', :project_id, true)")
RUN_STATUS = flat("""
    SELECT capture_status FROM runs
    WHERE id = :run AND project_id = :project FOR UPDATE
""")
STREAMS = flat("SELECT id FROM run_streams WHERE run_id = :run AND project_id = :project")
EVENTS = flat("""
    SELECT event_id, run_id, stream_id, sequence, schema_version, event_type,
           occurred_at, trace_id, span_id, parent_event_ids, invocation_id, payload, replay_safe
    FROM events WHERE run_id = :run AND project_id = :project
    ORDER BY stream_id, sequence
""")
ARTIFACTS = flat("""
    SELECT id, name, media_type, sha256_hash, size_bytes FROM artifacts
    WHERE project_id = :project AND run_id = :run ORDER BY id
""")
RECORD = flat("""
    INSERT INTO recordings (id, project_id, run_id, schema_version, manifest, sha256_hash)
    VALUES (:id, :project, :run, :schema, CAST(:manifest AS jsonb), :hash)
""")
FINISH = flat("""
    UPDATE runs SET capture_status = :capture, execution_outcome = :outcome,
      finished_at = GREATEST(clock_timestamp(), started_at)
    WHERE id = :run AND project_id = :project
""")
COMPLETE_JOB = flat("""
    UPDATE jobs SET status = 'succeeded', outcome = 'succeeded',
        finished_at = clock_timestamp(), lease_token = NULL,
        lease_expires_at = NULL, heartbeat_at = NULL, result_url = :url
    WHERE id = :job AND project_id = :project AND lease_token = :token
      AND status = 'running' AND lease_expires_at > clock_timestamp()
""")
SELECTS = (RUN_STATUS, STREAMS, EVENTS, ARTIFACTS)


class Result:
    def __init__(self, value=None, rows=(), rowcount=0):
        self.value, self.rows, self.rowcount = value, list(rows), rowcount

    def scalar_one_or_none(self):
        return self.value

    def mappings(self):
        return self

    def all(self):
        return self.rows


class Connection:
    def __init__(self, status="open", streams=(STREAM,), events=(), artifacts=(), job_rows=1):
        self.status, self.streams, self.events = status, streams, events
        self.artifacts, self.job_rows = artifacts, job_rows
        self.calls = []

    async def execute(self, statement, params=None):
        sql = flat(str(statement))
        self.calls.append((sql, params))
        if sql == RUN_STATUS:
            return Result(self.status)
        if sql == STREAMS:
            return Result(rows=[{"id": stream} for stream in self.streams])
        if sql == EVENTS:
            return Result(rows=self.events)
        if sql == ARTIFACTS:
            return Result(rows=self.artifacts)
        if sql == COMPLETE_JOB:
            return Result(rowcount=self.job_rows)
        if sql in (SET_PROJECT, RECORD, FINISH):
            return Result()
        raise AssertionError(f"unexpected statement: {sql}")


class Engine:
    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection


def row(n, stream, sequence, kind, payload):
    return {"event_id": UUID(f"0199b167-0000-7000-8000-0000000001{n:02d}"), "run_id": RUN,
            "stream_id": stream, "sequence": sequence, "schema_version": "1", "event_type": kind,
            "occurred_at": OCCURRED, "trace_id": None, "span_id": None, "parent_event_ids": [],
            "invocation_id": None, "payload": payload, "replay_safe": False}


STARTED = {"agent_name": "agent", "adapter": "manual", "adapter_version": "1"}


def finished_run(stream=STREAM, first=1):
    return [row(first, stream, 0, "run.started", STARTED),
            row(first + 1, stream, 1, "run.completed", {"outcome": "succeeded"})]


ARTIFACT_ROW = {"id": ARTIFACT, "name": "notes.txt", "media_type": "text/plain",
                "sha256_hash": "ab" * 32, "size_bytes": 12}


@pytest.fixture(autouse=True)
def fixed_recording_id(monkeypatch):
    monkeypatch.setattr(capture, "new_uuid7", lambda: RECORDING)


def run_seal(connection, **options):
    return asyncio.run(seal_run(Engine(connection), PROJECT, RUN, **options))


def reads():
    scope = {"run": RUN, "project": PROJECT}
    return [(SET_PROJECT, {"project_id": str(PROJECT)}), (RUN_STATUS, scope), (STREAMS, scope),
            (EVENTS, scope), (ARTIFACTS, {"project": PROJECT, "run": RUN})]


def writes(manifest, capture_status, outcome):
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return [(RECORD, {"id": RECORDING, "project": PROJECT, "run": RUN, "schema": "2",
                      "manifest": encoded.decode(), "hash": hashlib.sha256(encoded).hexdigest()}),
            (FINISH, {"capture": capture_status, "outcome": outcome, "run": RUN, "project": PROJECT})]


def test_a_finished_run_seals_complete_with_its_artifacts():
    connection = Connection(events=finished_run(), artifacts=[ARTIFACT_ROW])

    result = run_seal(connection)

    manifest = result["manifest"]
    assert result["recording_id"] == str(RECORDING)
    assert manifest["schema_version"] == "2"
    assert manifest["run_id"] == str(RUN)
    assert manifest["project_id"] == str(PROJECT)
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["execution_outcome"] == "succeeded"
    assert manifest["artifacts"] == [{"id": str(ARTIFACT), "name": "notes.txt",
                                      "content_type": "text/plain", "sha256": "ab" * 32,
                                      "size_bytes": 12}]
    assert connection.calls == reads() + writes(manifest, "sealed_complete", "succeeded")


def test_every_stream_must_end_in_its_own_terminal_event():
    # OTHER_STREAM only starts; the terminal event on STREAM does not cover it.
    events = finished_run() + [row(3, OTHER_STREAM, 0, "run.started", STARTED)]
    connection = Connection(streams=(STREAM, OTHER_STREAM), events=events)

    with pytest.raises(IncompleteCapture):
        run_seal(connection)
    assert connection.calls == reads()


def test_an_acknowledged_incomplete_run_seals_incomplete():
    events = finished_run() + [row(3, OTHER_STREAM, 0, "run.started", STARTED)]
    connection = Connection(streams=(STREAM, OTHER_STREAM), events=events)

    manifest = run_seal(connection, acknowledge_incomplete=True)["manifest"]

    assert manifest["capture_completeness"] == "sealed_incomplete"
    assert manifest["artifacts"] == []
    assert connection.calls == reads() + writes(manifest, "sealed_incomplete", manifest["execution_outcome"])


def test_a_failed_run_is_a_terminal_event_too():
    events = [row(1, STREAM, 0, "run.started", STARTED),
              row(2, STREAM, 1, "run.failed", {"outcome": "failed", "error": "boom"})]
    connection = Connection(events=events)

    manifest = run_seal(connection)["manifest"]

    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["execution_outcome"] == "failed"


@pytest.mark.parametrize(("status", "from_worker"), [
    (None, False), ("sealing", False), ("sealed_complete", False),
    ("open", True), (None, True),
])
def test_only_an_open_run_or_a_worker_sealing_one_may_seal(status, from_worker):
    connection = Connection(status=status, events=finished_run())
    with pytest.raises(CaptureConflict, match="^Run is sealed or unavailable$"):
        run_seal(connection, from_worker=from_worker, job_id=JOB, lease_token=LEASE)
    assert connection.calls == reads()[:2]


def test_the_worker_completes_its_job_under_its_lease():
    connection = Connection(status="sealing", events=finished_run())

    result = run_seal(connection, from_worker=True, job_id=JOB, lease_token=LEASE)

    assert result["recording_id"] == str(RECORDING)
    assert connection.calls == reads() + writes(result["manifest"], "sealed_complete", "succeeded") + [
        (COMPLETE_JOB, {"job": JOB, "project": PROJECT, "token": LEASE,
                        "url": f"/v1/projects/{PROJECT}/recordings/{RECORDING}"})]


@pytest.mark.parametrize("rows", [0, 2])
def test_the_worker_fails_when_its_lease_did_not_complete_exactly_one_job(rows):
    connection = Connection(status="sealing", events=finished_run(), job_rows=rows)
    with pytest.raises(CaptureConflict, match="^Worker lease expired$"):
        run_seal(connection, from_worker=True, job_id=JOB, lease_token=LEASE)


@pytest.mark.parametrize(("job", "lease"), [(None, LEASE), (JOB, None), (None, None)])
def test_the_worker_needs_both_job_and_lease(job, lease):
    connection = Connection(status="sealing", events=finished_run())
    with pytest.raises(CaptureConflict, match="^Worker lease is required$"):
        run_seal(connection, from_worker=True, job_id=job, lease_token=lease)
    assert connection.calls[-1][0] == FINISH
