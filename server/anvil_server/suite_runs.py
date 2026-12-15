"""Regression suites on the server: versions, runs and case evaluation.

A suite version is a strictly parsed ``RegressionSuite``. Running a version
queues one recorded re-execution job per case and the run's own
``suite_run`` job. The worker leaves that job queued until every case job has
finished, then evaluates each case's assertions against the case's attempt
evidence and stores the results with the job's success, in one transaction.

The server never opens a case's ``recording.file``. It resolves
``recording.sha256`` to the project's sealed recording with that manifest
hash, which ``GET /recordings/{id}`` reports as ``manifest_hash``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from uuid import UUID

import rfc8785
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from . import audit
from .attempt_provenance import verify_evidence
from .database import project_connection
from .identifiers import new_uuid7
from .jobs import JobQueue, LeaseLost, claim_success, run_with_heartbeat
from .reexecutions import Budgets, ReexecutionRequest, queue_reexecution
from .suites import Assertion, Evidence, Suite, evaluate, parse_suite
from .suites.models import Case
from .suites.status import CaseStatus, aggregate_cases

# What `agent_versions` accepts. The suite grammar also allows a registry
# port, which the table does not.
AGENT_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}")

# Attempt failures that are the agent's own behaviour, observed under
# complete and exactly matched fixtures.
AGENT_FAILURES = frozenset({"fixture_mismatch", "resource_budget_exceeded"})

# Supervisor resource counts to suite budget names.
MEASURED_BUDGETS = {"model_calls": "max_model_calls", "tool_calls": "max_tool_calls",
                    "input_tokens": "max_input_tokens", "output_tokens": "max_output_tokens"}

MAX_DETAIL = 4096


class SuiteRejected(ValueError):
    """The suite parses but cannot run here. The message names the case."""


class SuiteConflict(ValueError):
    """A case's recording is not in the project or cannot be replayed."""


class IdempotencyConflict(ValueError):
    """The idempotency key was used for a different request."""


def case_budgets(case: Case) -> Budgets:
    budgets = case.budgets
    try:
        return Budgets(wall_time_seconds=budgets.max_wall_time_seconds,
                       max_model_calls=budgets.max_model_calls,
                       max_tool_calls=budgets.max_tool_calls,
                       max_input_tokens=budgets.max_input_tokens,
                       max_output_tokens=budgets.max_output_tokens,
                       max_spend_micro_usd=round(budgets.max_estimated_model_spend_usd * 1_000_000))
    except ValidationError as error:
        raise SuiteRejected(f"Case {case.id}: budgets exceed what the runner accepts") from error


def parse_runnable(source: str) -> Suite:
    """Parse a suite and reject what the recorded runner cannot honour.

    Raises ``SuiteError`` for an invalid document and ``SuiteRejected`` for a
    valid one that asks for fault plans, initial state or an agent the
    project's agent registry cannot hold.
    """
    suite = parse_suite(source)
    for case in suite.cases:
        if case.fault_plan is not None or case.initial_state:
            raise SuiteRejected(f"Case {case.id}: fault plans and initial state cannot run yet")
        agent = case.agent
        if (not AGENT_IMAGE.fullmatch(agent.image) or len(agent.entrypoint) > 512
                or len(agent.adapter) > 64 or len(agent.adapter_version) > 64):
            raise SuiteRejected(f"Case {case.id}: agent cannot be registered "
                                "(image must be repository@sha256:<digest> without a port)")
        case_budgets(case)
    return suite


def case_evidence(attempt: Mapping) -> Evidence | None:
    """What a case's attempt observed about the agent, or None if nothing.

    A succeeded attempt, a strict fixture mismatch and a budget overrun are
    the agent's behaviour under complete, exactly matched fixtures. A timeout,
    a runner error or a cancellation says nothing about the agent.
    """
    outcome, failure = attempt.get("outcome"), attempt.get("failure_code")
    if outcome == "succeeded":
        observed = "succeeded"
    elif outcome == "failed" and failure in AGENT_FAILURES:
        observed = "failed"
    else:
        return None
    budgets = {"max_wall_time_seconds": attempt["duration_ms"] / 1000}
    fields = {"complete": True, "alignment": "exact", "outcome": observed}
    resources = attempt.get("resources")
    if resources is not None:
        budgets |= {MEASURED_BUDGETS[name]: float(value) for name, value in resources.items()
                    if name in MEASURED_BUDGETS}
        if "spend_micro_usd" in resources:
            budgets["max_estimated_model_spend_usd"] = resources["spend_micro_usd"] / 1_000_000
        # Resources are reported only after the supervisor finished the
        # fixture session, which fails while any recorded call is unserved.
        fields["unmatched_fixtures"] = 0
    return Evidence(**fields, budgets=budgets)


def evaluate_case(assertions: Sequence[Mapping], job_status: str, job_error: str | None,
                  attempt: Mapping | None) -> tuple[CaseStatus, str | None]:
    """Return a case's status and a short detail for anything but a pass."""
    if job_status == "cancelled" or (attempt is not None and attempt.get("outcome") == "cancelled"):
        return "cancelled", None
    if attempt is None:
        return "error", (job_error or "the case job finished without attempt evidence")[:MAX_DETAIL]
    evidence = case_evidence(attempt)
    if evidence is None:
        return "error", f"attempt {attempt.get('outcome')}: {attempt.get('failure_code')}"
    notes = [f"attempt failed: {attempt['failure_code']}"] if attempt.get("failure_code") else []
    statuses = []
    for item in assertions:
        assertion = Assertion.model_validate(item)
        result = evaluate(assertion, evidence)
        statuses.append(result.status)
        if result.status != "pass":
            target = f"[{assertion.target}]" if assertion.target is not None else ""
            notes.append(f"{result.kind}{target}: {result.status} ({result.reason})")
    return aggregate_cases(statuses), "; ".join(notes)[:MAX_DETAIL] or None


def _digest(operation: str, body: Mapping) -> str:
    return hashlib.sha256(rfc8785.dumps({"operation": operation, **body})).hexdigest()


async def _replay(connection, project_id: UUID, key: str, digest: str) -> dict | None:
    """Hold the key for this transaction and return its earlier response, if any."""
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))"),
                             {"lock": f"{project_id}:{key}"})
    previous = (await connection.execute(text("""
        SELECT request_hash, response FROM idempotency_keys
        WHERE project_id = :project AND key = :key
    """), {"project": project_id, "key": key})).mappings().first()
    if previous is not None and previous["request_hash"] != digest:
        raise IdempotencyConflict("Idempotency key was used for a different request")
    return None if previous is None else previous["response"]


async def _remember(connection, project_id: UUID, key: str, digest: str, status: int,
                    response: dict) -> None:
    await connection.execute(text("""
        INSERT INTO idempotency_keys (project_id, key, request_hash, status_code, response)
        VALUES (:project, :key, :hash, :status, CAST(:response AS jsonb))
    """), {"project": project_id, "key": key, "hash": digest, "status": status,
           "response": json.dumps(response)})


async def _recording(connection, project_id: UUID, case: Case) -> UUID:
    row = (await connection.execute(text("""
        SELECT id, manifest FROM recordings WHERE project_id = :project AND sha256_hash = :hash
    """), {"project": project_id, "hash": case.recording.sha256})).mappings().first()
    if row is None:
        raise SuiteConflict(f"Case {case.id}: no recording in this project has manifest hash "
                            f"{case.recording.sha256}")
    if row["manifest"].get("replay_eligibility") != "eligible":
        raise SuiteConflict(f"Case {case.id}: the recording is not eligible for replay")
    return row["id"]


async def create_suite(engine: AsyncEngine, project_id: UUID, name: str, key: str) -> dict:
    digest = _digest("createSuite", {"name": name})
    async with project_connection(engine, project_id) as connection:
        previous = await _replay(connection, project_id, key, digest)
        if previous is not None:
            return previous
        row = (await connection.execute(text("""
            INSERT INTO suites (id, project_id, name) VALUES (:id, :project, :name)
            RETURNING id, created_at
        """), {"id": new_uuid7(), "project": project_id, "name": name})).mappings().one()
        suite = {"id": str(row["id"]), "project_id": str(project_id), "name": name,
                 "created_at": row["created_at"].isoformat()}
        await _remember(connection, project_id, key, digest, 201, suite)
    return suite


def _version(row: Mapping) -> dict:
    return {"id": str(row["id"]), "suite_id": str(row["suite_id"]), "version": row["version"],
            "hash": "sha256:" + row["definition_sha256"], "created_at": row["created_at"].isoformat()}


async def create_suite_version(engine: AsyncEngine, project_id: UUID, suite_id: UUID,
                               source: str, key: str) -> dict | None:
    """Store a suite version, or return the existing one with the same content.

    Returns ``None`` when the suite is not in the project.
    """
    suite = parse_runnable(source)
    definition = suite.model_dump(mode="json")
    definition_sha256 = hashlib.sha256(rfc8785.dumps(definition)).hexdigest()
    digest = _digest("createSuiteVersion", {"suite_id": str(suite_id), "yaml": source})
    async with project_connection(engine, project_id) as connection:
        previous = await _replay(connection, project_id, key, digest)
        if previous is not None:
            return previous
        found = (await connection.execute(text("""
            SELECT id FROM suites WHERE project_id = :project AND id = :suite FOR UPDATE
        """), {"project": project_id, "suite": suite_id})).scalar_one_or_none()
        if found is None:
            return None
        for case in suite.cases:
            await _recording(connection, project_id, case)
        row = (await connection.execute(text("""
            SELECT id, suite_id, version, definition_sha256, created_at FROM suite_versions
            WHERE project_id = :project AND suite_id = :suite AND definition_sha256 = :hash
        """), {"project": project_id, "suite": suite_id, "hash": definition_sha256})).mappings().first()
        if row is None:
            # The suite row lock above serializes version numbering.
            number = (await connection.execute(text("""
                SELECT coalesce(max(version), 0) + 1 FROM suite_versions
                WHERE project_id = :project AND suite_id = :suite
            """), {"project": project_id, "suite": suite_id})).scalar_one()
            row = (await connection.execute(text("""
                INSERT INTO suite_versions (id, project_id, suite_id, version, definition,
                  definition_sha256)
                VALUES (:id, :project, :suite, :version, CAST(:definition AS jsonb), :hash)
                RETURNING id, suite_id, version, definition_sha256, created_at
            """), {"id": new_uuid7(), "project": project_id, "suite": suite_id, "version": number,
                   "definition": json.dumps(definition), "hash": definition_sha256})).mappings().one()
        version = _version(row)
        await _remember(connection, project_id, key, digest, 201, version)
    return version


async def create_suite_run(engine: AsyncEngine, project_id: UUID, suite_version_id: UUID,
                           key: str) -> dict | None:
    """Queue a re-execution job per case and the run's evaluation job.

    Returns ``None`` when the version is not in the project. Raises
    ``SuiteConflict`` when a case's recording is gone or not replayable.
    """
    digest = _digest("createSuiteRun", {"suite_version_id": str(suite_version_id)})
    async with project_connection(engine, project_id) as connection:
        previous = await _replay(connection, project_id, key, digest)
        if previous is not None:
            return previous
        definition = (await connection.execute(text("""
            SELECT definition FROM suite_versions WHERE project_id = :project AND id = :version
        """), {"project": project_id, "version": suite_version_id})).scalar_one_or_none()
        if definition is None:
            return None
        suite = Suite.model_validate(definition)
        run_id, job_id = new_uuid7(), new_uuid7()
        await connection.execute(text("""
            INSERT INTO jobs (id, project_id, kind) VALUES (:job, :project, 'suite_run')
        """), {"job": job_id, "project": project_id})
        await connection.execute(text("""
            INSERT INTO suite_runs (id, project_id, suite_version_id, job_id)
            VALUES (:id, :project, :version, :job)
        """), {"id": run_id, "project": project_id, "version": suite_version_id, "job": job_id})
        recordings: list[UUID] = []
        for position, case in enumerate(suite.cases):
            recording_id = await _recording(connection, project_id, case)
            agent = case.agent
            agent_id = (await connection.execute(text("""
                INSERT INTO agent_versions (id, project_id, image, entrypoint, adapter, adapter_version)
                VALUES (:id, :project, :image, :entrypoint, :adapter, :version)
                ON CONFLICT (project_id, image, entrypoint, adapter, adapter_version)
                DO UPDATE SET image = EXCLUDED.image
                RETURNING id
            """), {"id": new_uuid7(), "project": project_id, "image": agent.image,
                   "entrypoint": agent.entrypoint, "adapter": agent.adapter,
                   "version": agent.adapter_version})).scalar_one()
            reexecution_id, _ = await queue_reexecution(connection, project_id, ReexecutionRequest(
                recording_id=recording_id, agent_version_id=agent_id, model_mode="recorded",
                fixture_matching="strict", initial_state={}, seed=case.seed,
                budgets=case_budgets(case)))
            await connection.execute(text("""
                INSERT INTO case_results (suite_run_id, project_id, case_id, position, reexecution_id)
                VALUES (:run, :project, :case, :position, :reexecution)
            """), {"run": run_id, "project": project_id, "case": case.id, "position": position,
                   "reexecution": reexecution_id})
            if recording_id not in recordings:
                recordings.append(recording_id)
        accepted = {"job_id": str(job_id), "job_url": f"/v1/projects/{project_id}/jobs/{job_id}",
                    "status": "queued", "suite_run_id": str(run_id)}
        await _remember(connection, project_id, key, digest, 202, accepted)
        await audit.record(connection, project_id, kind="replay", reason="suite_run_queued",
                           root_ids=recordings, resource_ids=[suite_version_id, run_id])
    return accepted


async def get_suite_run(engine: AsyncEngine, project_id: UUID, suite_run_id: UUID) -> dict | None:
    """A run and its evaluated cases. Cases appear once the run's job has evaluated them."""
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT suite_runs.id, suite_runs.suite_version_id, suite_runs.job_id,
                   suite_runs.created_at, jobs.status,
                   EXISTS (
                     SELECT 1 FROM case_results
                     JOIN reexecution_requests ON reexecution_requests.id = case_results.reexecution_id
                     JOIN jobs AS case_jobs ON case_jobs.project_id = reexecution_requests.project_id
                       AND case_jobs.id = reexecution_requests.job_id
                     WHERE case_results.project_id = suite_runs.project_id
                       AND case_results.suite_run_id = suite_runs.id
                       AND case_jobs.status <> 'queued') AS started
            FROM suite_runs JOIN jobs ON jobs.project_id = suite_runs.project_id
              AND jobs.id = suite_runs.job_id
            WHERE suite_runs.project_id = :project AND suite_runs.id = :id
        """), {"project": project_id, "id": suite_run_id})).mappings().first()
        if row is None:
            return None
        cases = (await connection.execute(text("""
            SELECT case_id, status, detail, reexecution_id FROM case_results
            WHERE project_id = :project AND suite_run_id = :run AND status IS NOT NULL
            ORDER BY position
        """), {"project": project_id, "run": suite_run_id})).mappings().all()
    # The run's own job waits in the queue while its cases execute.
    status = "running" if row["status"] == "queued" and row["started"] else row["status"]
    return {"id": str(row["id"]), "suite_version_id": str(row["suite_version_id"]),
            "status": status, "job_id": str(row["job_id"]),
            "cases": [{"name": case["case_id"], "status": case["status"],
                       "reexecution_id": str(case["reexecution_id"]),
                       **({"detail": case["detail"]} if case["detail"] else {})} for case in cases],
            "created_at": row["created_at"].isoformat()}


async def process_suite_run(engine: AsyncEngine, project_id: UUID, job_id: UUID) -> bool:
    queue = JobQueue(engine, timedelta(seconds=30))
    token = new_uuid7()
    if await queue.acquire_job(project_id, job_id, token) is None:
        return False

    async def evaluate_run() -> bool:
        async with project_connection(engine, project_id) as connection:
            run = (await connection.execute(text("""
                SELECT suite_runs.id, suite_versions.definition FROM suite_runs
                JOIN suite_versions ON suite_versions.project_id = suite_runs.project_id
                  AND suite_versions.id = suite_runs.suite_version_id
                WHERE suite_runs.project_id = :project AND suite_runs.job_id = :job
            """), {"project": project_id, "job": job_id})).mappings().first()
            if run is None:
                raise SuiteConflict("Suite run is no longer available")
            cases = (await connection.execute(text("""
                SELECT case_results.case_id, case_jobs.status, case_jobs.error,
                       attempt.evidence, attempt.digest
                FROM case_results
                JOIN reexecution_requests ON reexecution_requests.id = case_results.reexecution_id
                JOIN jobs AS case_jobs ON case_jobs.project_id = reexecution_requests.project_id
                  AND case_jobs.id = reexecution_requests.job_id
                LEFT JOIN LATERAL (
                  SELECT evidence, digest FROM attempt_evidence
                  WHERE attempt_evidence.project_id = case_jobs.project_id
                    AND attempt_evidence.job_id = case_jobs.id
                  ORDER BY attempt_evidence.created_at DESC, attempt_evidence.id DESC LIMIT 1
                ) AS attempt ON true
                WHERE case_results.project_id = :project AND case_results.suite_run_id = :run
                ORDER BY case_results.position
            """), {"project": project_id, "run": run["id"]})).mappings().all()
            assertions = {case["id"]: case["assertions"] for case in run["definition"]["cases"]}
            for case in cases:
                attempt = case["evidence"]
                if attempt is not None and (attempt.get("sha256") != case["digest"]
                                            or not verify_evidence(attempt)):
                    status, detail = "error", "attempt evidence failed its checksum"
                else:
                    status, detail = evaluate_case(assertions[case["case_id"]], case["status"],
                                                   case["error"], attempt)
                await connection.execute(text("""
                    UPDATE case_results SET status = :status, detail = :detail
                    WHERE project_id = :project AND suite_run_id = :run AND case_id = :case
                """), {"status": status, "detail": detail, "project": project_id,
                       "run": run["id"], "case": case["case_id"]})
            await claim_success(connection, project_id, job_id, token,
                                f"/v1/projects/{project_id}/suite-runs/{run['id']}")
        return True

    try:
        return await run_with_heartbeat(queue, project_id, job_id, token, evaluate_run)
    except LeaseLost:
        return False
    except Exception as error:
        await queue.release(project_id, job_id, token, "suite evaluation failed: " + type(error).__name__)
        return False
