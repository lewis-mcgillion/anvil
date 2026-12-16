"""``process_comparison`` without PostgreSQL.

The worker step that resolves a queued comparison is otherwise reached only by
the PostgreSQL integration tests. These tests replace the database connection,
the job queue and the detector with recording fakes, so every statement the
step issues, every value it binds and every branch it takes is asserted
directly: acquiring the lease, missing inputs, a detector failure (including a
recording with no canonical form), a successful report and a lost lease.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from anvil_server import comparisons
from anvil_server.canonical import NO_CANONICAL_FORM, CanonicalizationError
from anvil_server.divergence.gating import Gate
from anvil_server.jobs import LeaseLost

PROJECT = uuid.UUID("0199b167-0000-7000-8000-000000000011")
JOB = uuid.UUID("0199b167-0000-7000-8000-000000000021")
COMPARISON = uuid.UUID("0199b167-0000-7000-8000-000000000031")
RECORDING = uuid.UUID("0199b167-0000-7000-8000-000000000041")
BASELINE_RUN = uuid.UUID("0199b167-0000-7000-8000-000000000051")
CANDIDATE_RUN = uuid.UUID("0199b167-0000-7000-8000-000000000061")
ENGINE = object()

SELECT_ENTRY = """
    SELECT comparisons.id, comparisons.baseline_recording_id,
           comparisons.candidate_run_id, recordings.run_id AS baseline_run_id
    FROM comparisons
    LEFT JOIN recordings ON recordings.id = comparisons.baseline_recording_id
      AND recordings.project_id = comparisons.project_id
    WHERE comparisons.project_id = :project AND comparisons.job_id = :job
"""
UPDATE_REPORT = """
    UPDATE comparisons SET deterministic = :deterministic,
      alignment_confidence = :confidence, report_version = :version,
      report = CAST(:report AS jsonb), finished_at = clock_timestamp()
    WHERE project_id = :project AND id = :comparison
"""
INSERT_DIVERGENCE = """
    INSERT INTO comparison_divergences (id, comparison_id, project_id,
      ordinal, category, summary, evidence_event_ids)
    VALUES (:id, :comparison, :project, :ordinal, :category, :summary,
      CAST(:evidence AS jsonb))
    ON CONFLICT (comparison_id, ordinal) DO NOTHING
"""


def normalized(sql) -> str:
    return " ".join(str(sql).split())


class Result:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row


class Connection:
    def __init__(self, world, number):
        self.world = world
        self.number = number

    async def execute(self, statement, params):
        self.world.statements.append((self.number, normalized(statement), params))
        return Result(self.world.entry)


class World:
    """Everything ``process_comparison`` touches, recorded in order."""

    def __init__(self):
        self.entry = {"id": COMPARISON, "baseline_recording_id": RECORDING,
                      "candidate_run_id": CANDIDATE_RUN, "baseline_run_id": BASELINE_RUN}
        self.acquired = {"id": JOB}
        self.connections = 0
        self.open = 0
        self.statements: list[tuple[int, str, dict]] = []
        self.calls: list[tuple] = []
        self.events = {BASELINE_RUN: [{"side": "baseline"}],
                       CANDIDATE_RUN: [{"side": "candidate"}]}
        self.compare_error: Exception | None = None
        self.claim_error: Exception | None = None
        self.rows = [
            {"category": "tool_arguments", "summary": "s" * 3000,
             "evidence_event_ids": ["e1", "e2"]},
            {"category": "missing_step", "summary": "short",
             "evidence_event_ids": []},
        ]
        self.tokens = iter(uuid.UUID(int=n) for n in range(1, 100))


@pytest.fixture
def world(monkeypatch):
    world = World()

    class Queue:
        def __init__(self, engine, lease_duration):
            assert engine is ENGINE
            assert lease_duration == timedelta(seconds=60)
            world.calls.append(("queue",))

        async def acquire_job(self, project_id, job_id, token):
            world.calls.append(("acquire", project_id, job_id, token))
            return world.acquired

        async def release(self, project_id, job_id, token, error):
            world.calls.append(("release", project_id, job_id, token, error))
            return "failed"

    @contextlib.asynccontextmanager
    async def project_connection(engine, project_id):
        assert engine is ENGINE
        assert project_id == PROJECT
        world.connections += 1
        world.open += 1
        try:
            yield Connection(world, world.connections)
        finally:
            world.open -= 1

    async def events(connection, project_id, run_id):
        assert isinstance(connection, Connection)
        assert world.open == 1
        assert project_id == PROJECT
        world.calls.append(("events", connection.number, run_id))
        return world.events[run_id]

    async def fail(engine, project_id, job_id, token, detail):
        assert engine is ENGINE
        world.calls.append(("fail", project_id, job_id, token, detail))

    async def sealed_complete(connection, project_id, run_ids):
        assert isinstance(connection, Connection)
        assert world.open == 1
        assert project_id == PROJECT
        assert tuple(run_ids) == (BASELINE_RUN, CANDIDATE_RUN)
        return {BASELINE_RUN, CANDIDATE_RUN}

    def compare(baseline, candidate, *, baseline_complete, candidate_complete):
        assert baseline_complete is True and candidate_complete is True
        world.calls.append(("compare", baseline, candidate))
        if world.compare_error is not None:
            raise world.compare_error
        return SimpleNamespace(
            deterministic="fail",
            alignment=SimpleNamespace(confidence="high"),
            describe=lambda: {"deterministic": "fail", "findings": 2, "outcome": "stale"},
        )

    def aggregate(**kwargs):
        assert set(kwargs) == {"deterministic", "gate"}
        assert isinstance(kwargs["gate"], Gate)
        world.calls.append(("aggregate", kwargs["deterministic"]))
        return SimpleNamespace(describe=lambda: {"result": "fail"})

    def divergence_rows(comparison):
        assert comparison.deterministic == "fail"
        return world.rows

    async def claim_success(connection, project_id, job_id, token):
        assert world.open == 1
        world.calls.append(("success", connection.number, project_id, job_id, token))
        if world.claim_error is not None:
            raise world.claim_error

    monkeypatch.setattr(comparisons, "JobQueue", Queue)
    monkeypatch.setattr(comparisons, "project_connection", project_connection)
    monkeypatch.setattr(comparisons, "_events", events)
    monkeypatch.setattr(comparisons, "_sealed_complete", sealed_complete)
    monkeypatch.setattr(comparisons, "_fail", fail)
    monkeypatch.setattr(comparisons, "compare", compare)
    monkeypatch.setattr(comparisons, "aggregate", aggregate)
    monkeypatch.setattr(comparisons, "divergence_rows", divergence_rows)
    monkeypatch.setattr(comparisons, "claim_success", claim_success)
    monkeypatch.setattr(comparisons, "new_uuid7", lambda: next(world.tokens))
    return world


def process() -> bool:
    return asyncio.run(comparisons.process_comparison(ENGINE, PROJECT, JOB))


TOKEN = uuid.UUID(int=1)


def test_a_job_that_cannot_be_acquired_is_not_touched(world):
    world.acquired = None
    assert process() is False
    assert world.calls == [("queue",), ("acquire", PROJECT, JOB, TOKEN)]
    assert world.statements == []


def test_a_resolved_comparison_stores_its_report_and_findings(world):
    assert process() is True

    assert world.calls == [
        ("queue",),
        ("acquire", PROJECT, JOB, TOKEN),
        ("events", 2, BASELINE_RUN),
        ("events", 2, CANDIDATE_RUN),
        ("compare", [{"side": "baseline"}], [{"side": "candidate"}]),
        ("aggregate", "fail"),
        ("success", 3, PROJECT, JOB, TOKEN),
    ]
    assert world.open == 0
    assert [(n, sql) for n, sql, _ in world.statements] == [
        (1, normalized(SELECT_ENTRY)),
        (3, normalized(UPDATE_REPORT)),
        (3, normalized(INSERT_DIVERGENCE)),
        (3, normalized(INSERT_DIVERGENCE)),
    ]
    select, update, first, second = (params for _, _, params in world.statements)
    assert select == {"project": PROJECT, "job": JOB}

    report = json.loads(update.pop("report"))
    assert report == {"deterministic": "fail", "findings": 2, "outcome": {"result": "fail"}}
    assert update == {"project": PROJECT, "comparison": COMPARISON,
                      "deterministic": "fail", "confidence": "high",
                      "version": comparisons.REPORT_VERSION}
    assert comparisons.REPORT_VERSION == "1"

    assert json.loads(first.pop("evidence")) == ["e1", "e2"]
    assert first == {"id": uuid.UUID(int=2), "comparison": COMPARISON, "project": PROJECT,
                     "ordinal": 0, "category": "tool_arguments", "summary": "s" * 2048}
    assert json.loads(second.pop("evidence")) == []
    assert second == {"id": uuid.UUID(int=3), "comparison": COMPARISON, "project": PROJECT,
                      "ordinal": 1, "category": "missing_step", "summary": "short"}


def test_a_comparison_with_no_findings_writes_only_the_report(world):
    world.rows = []
    assert process() is True
    assert [sql for _, sql, _ in world.statements] == [
        normalized(SELECT_ENTRY), normalized(UPDATE_REPORT)]
    assert world.calls[-1] == ("success", 3, PROJECT, JOB, TOKEN)


@pytest.mark.parametrize("entry", [None, "no-baseline-run"])
def test_missing_inputs_fail_the_job(world, entry):
    if entry is None:
        world.entry = None
    else:
        world.entry = {**world.entry, "baseline_run_id": None}
    assert process() is False
    assert world.calls == [
        ("queue",),
        ("acquire", PROJECT, JOB, TOKEN),
        ("fail", PROJECT, JOB, TOKEN, "comparison inputs are no longer available"),
    ]
    assert len(world.statements) == 1


def test_a_detector_error_fails_the_job_with_its_type(world):
    world.compare_error = KeyError("payload")
    assert process() is False
    assert world.calls[-1] == ("fail", PROJECT, JOB, TOKEN, "comparison failed: KeyError")
    assert [c[0] for c in world.calls] == ["queue", "acquire", "events", "events",
                                           "compare", "fail"]
    assert len(world.statements) == 1


def test_a_recording_with_no_canonical_form_says_why(world):
    world.compare_error = CanonicalizationError("integer 1152921504606846976")
    assert process() is False
    detail = world.calls[-1][4]
    assert detail == "comparison failed: CanonicalizationError: " + NO_CANONICAL_FORM
    assert "1152921504606846976" not in detail
    assert world.calls[-1] == ("fail", PROJECT, JOB, TOKEN, detail)


def test_a_lease_lost_while_storing_releases_the_job(world):
    world.claim_error = LeaseLost("gone")
    assert process() is False
    assert world.calls[-2:] == [
        ("success", 3, PROJECT, JOB, TOKEN),
        ("release", PROJECT, JOB, TOKEN, "comparison lease lost"),
    ]
    assert world.open == 0


def test_a_lease_lost_while_failing_releases_the_job(world, monkeypatch):
    world.entry = None

    async def fail(engine, project_id, job_id, token, detail):
        raise LeaseLost("gone")

    monkeypatch.setattr(comparisons, "_fail", fail)
    assert process() is False
    assert world.calls[-1] == ("release", PROJECT, JOB, TOKEN, "comparison lease lost")
