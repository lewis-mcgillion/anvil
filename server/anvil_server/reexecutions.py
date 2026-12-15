"""Re-execution jobs: run registered agent code against a recording's fixtures.

A request is stored next to its job in one transaction and the worker runs it
in the isolated runner. Every model and tool call the runner makes is served
from the recording's strictly matched fixtures, and the supervisor counts what
it served, so the attempt evidence records budgets the agent cannot misreport.

Only recorded mode runs today. Live models, fault plans, provider profiles and
initial state are rejected at the API because the runner protocol has nowhere
to carry them; accepting and then ignoring them would misreport the run.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import defaultdict
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from . import audit
from .attempt_provenance import load_evidence, run_persisted_attempt
from .canonical import canonical_bytes
from .database import project_connection
from .identifiers import new_uuid7
from .jobs import JobQueue
from .replay.fixtures import FIXTURE_VERSION, Fixture, FixtureSession, ReplayError
from .runner_events import run_persisted_recorded_session
from .runner_fixtures import RecordedRunnerFixtures
from .runner_pb2 import MODEL_MODE_RECORDED, SupervisorMessage
from .runner_policy import IsolationUnavailable, RunnerLaunch

UINT32 = 2**32 - 1


class Budgets(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wall_time_seconds: int = Field(default=120, ge=1, le=UINT32)
    max_model_calls: int = Field(default=20, ge=0, le=UINT32)
    max_tool_calls: int = Field(default=100, ge=0, le=UINT32)
    max_input_tokens: int = Field(default=20000, ge=0, le=UINT32)
    max_output_tokens: int = Field(default=10000, ge=0, le=UINT32)
    max_spend_micro_usd: int = Field(default=1000000, ge=0, le=2**63 - 1)


class FaultPlanRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class ReexecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recording_id: UUID
    agent_version_id: UUID
    model_mode: Literal["recorded", "live"]
    fixture_matching: Literal["strict"]
    initial_state: dict
    seed: int | None = Field(default=None, ge=0, le=2**63 - 1)
    fault_plan: FaultPlanRef | None = None
    budgets: Budgets | None = None
    provider_profile_id: UUID | None = None

    def unsupported(self) -> bool:
        return bool(self.model_mode != "recorded" or self.fault_plan or self.provider_profile_id
                    or self.initial_state)


# API budget names to the names attempt provenance enforces.
PROVENANCE_BUDGETS = {
    "wall_time_seconds": "wall_seconds", "max_model_calls": "model_calls",
    "max_tool_calls": "tool_calls", "max_input_tokens": "input_tokens",
    "max_output_tokens": "output_tokens", "max_spend_micro_usd": "max_spend_micro_usd",
}


class ReexecutionError(ValueError):
    """A re-execution cannot be created or its recording cannot be replayed."""


class RecordingNotReplayable(ReexecutionError):
    pass


async def create_reexecution(engine: AsyncEngine, project_id: UUID, request: ReexecutionRequest,
                             idempotency_key: str) -> dict | None:
    """Queue a re-execution and return its accepted envelope.

    Returns ``None`` when the idempotency key was used for a different request.
    Raises ``ReexecutionError`` when the recording or agent version is not in
    the project, and ``RecordingNotReplayable`` when sealing found it ineligible.
    """
    stored = request.model_dump(mode="json", exclude_none=True)
    digest = hashlib.sha256(canonical_bytes(stored)).hexdigest()
    async with project_connection(engine, project_id) as connection:
        await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))"),
                                 {"lock": f"{project_id}:{idempotency_key}"})
        previous = (await connection.execute(text("""
            SELECT request_hash, response FROM idempotency_keys
            WHERE project_id = :project AND key = :key
        """), {"project": project_id, "key": idempotency_key})).mappings().first()
        if previous is not None:
            return previous["response"] if previous["request_hash"] == digest else None
        reexecution_id, job_id = await queue_reexecution(connection, project_id, request)
        response = {"job_id": str(job_id), "job_url": f"/v1/projects/{project_id}/jobs/{job_id}",
                    "status": "queued", "reexecution_id": str(reexecution_id)}
        await connection.execute(text("""
            INSERT INTO idempotency_keys (project_id, key, request_hash, status_code, response)
            VALUES (:project, :key, :hash, 202, CAST(:response AS jsonb))
        """), {"project": project_id, "key": idempotency_key, "hash": digest,
               "response": json.dumps(response)})
        await audit.record(connection, project_id, kind="replay", reason="reexecution_queued",
                           root_ids=[request.recording_id],
                           resource_ids=[request.agent_version_id, reexecution_id])
    return response


async def queue_reexecution(connection, project_id: UUID,
                            request: ReexecutionRequest) -> tuple[UUID, UUID]:
    """Store a request and its job in the caller's transaction.

    Returns the re-execution and job IDs. Raises ``ReexecutionError`` when the
    recording or agent version is not in the project, and
    ``RecordingNotReplayable`` when sealing found the recording ineligible.
    """
    stored = request.model_dump(mode="json", exclude_none=True)
    recording = (await connection.execute(text("""
        SELECT recordings.manifest FROM recordings
        WHERE recordings.project_id = :project AND recordings.id = :recording
    """), {"project": project_id, "recording": request.recording_id})).scalar_one_or_none()
    agent = (await connection.execute(text("""
        SELECT id FROM agent_versions WHERE project_id = :project AND id = :agent
    """), {"project": project_id, "agent": request.agent_version_id})).scalar_one_or_none()
    if recording is None or agent is None:
        raise ReexecutionError("Recording or agent version not found")
    if recording.get("replay_eligibility") != "eligible":
        raise RecordingNotReplayable("Recording is not eligible for replay")
    reexecution_id, job_id = new_uuid7(), new_uuid7()
    await connection.execute(text("""
        INSERT INTO jobs (id, project_id, kind) VALUES (:job, :project, 'reexecution')
    """), {"job": job_id, "project": project_id})
    await connection.execute(text("""
        INSERT INTO reexecution_requests (id, project_id, job_id, recording_id,
          agent_version_id, request, request_digest)
        VALUES (:id, :project, :job, :recording, :agent, CAST(:request AS jsonb), :digest)
    """), {"id": reexecution_id, "project": project_id, "job": job_id,
           "recording": request.recording_id, "agent": request.agent_version_id,
           "request": json.dumps(stored),
           "digest": hashlib.sha256(canonical_bytes(stored)).hexdigest()})
    return reexecution_id, job_id


async def get_reexecution(engine: AsyncEngine, project_id: UUID, reexecution_id: UUID) -> dict | None:
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT reexecution_requests.id, reexecution_requests.job_id, reexecution_requests.request,
                   reexecution_requests.created_at, jobs.status,
                   (SELECT attempt_evidence.id FROM attempt_evidence
                    WHERE attempt_evidence.project_id = reexecution_requests.project_id
                      AND attempt_evidence.job_id = reexecution_requests.job_id
                    ORDER BY attempt_evidence.created_at DESC, attempt_evidence.id DESC
                    LIMIT 1) AS evidence_id
            FROM reexecution_requests JOIN jobs ON jobs.id = reexecution_requests.job_id
              AND jobs.project_id = reexecution_requests.project_id
            WHERE reexecution_requests.project_id = :project AND reexecution_requests.id = :id
        """), {"project": project_id, "id": reexecution_id})).mappings().first()
    if row is None:
        return None
    result = {"id": str(row["id"]), "request": row["request"], "status": row["status"],
              "job_id": str(row["job_id"]), "candidate_run_id": None,
              "created_at": row["created_at"].isoformat()}
    if row["evidence_id"] is not None:
        evidence = await load_evidence(engine, project_id, row["job_id"], row["evidence_id"])
        result["manifest"] = manifest_from_provenance(evidence["provenance"])
    return result


def manifest_from_provenance(provenance: Mapping) -> dict:
    names = {value: key for key, value in PROVENANCE_BUDGETS.items()}
    return {"image": provenance["image_digest"], "adapter": provenance["adapter"],
            "adapter_version": provenance["adapter_version"],
            "model_mode": provenance["model_mode"], "fixtures_hash": provenance["fixtures_hash"],
            "budgets": {names[key]: value for key, value in provenance["budgets"].items()}}


def recorded_fixtures(events: list[Mapping]) -> list[Fixture]:
    """Pair each recorded model or tool request with its completion.

    Calls are keyed by invocation and consumed in recorded order. Anything the
    runner could not be served exactly as recorded fails closed: redacted or
    unsafe payloads, missing usage or schema digests, streamed chunks, recorded
    failures and calls without a completion.
    """
    fixtures: list[Fixture] = []
    pending: dict[tuple[str, ...], tuple[str, Mapping]] = {}
    ordinals: dict[tuple[str, ...], int] = defaultdict(int)
    try:
        for event in events:
            kind, _, phase = event["type"].partition(".")
            if kind not in {"model", "tool"}:
                continue
            payload = event["payload"]
            if not event["invocation_id"] or payload.get("replay_safe") is not True or payload.get("redactions"):
                raise ReexecutionError("Recorded call is not replay-safe")
            path = (str(event["invocation_id"]),)
            if phase == "requested" and path not in pending:
                pending[path] = (kind, payload)
                continue
            if phase != "completed" or pending.get(path, ("",))[0] != kind:
                raise ReexecutionError("Recorded call has no replayable completion")
            requested = pending.pop(path)[1]
            if kind == "model":
                request = requested["request"]
                response = {"status": "completed", "response": payload["response"],
                            "input_tokens": payload["usage"]["input_tokens"],
                            "output_tokens": payload["usage"]["output_tokens"]}
            else:
                request = {"tool_name": requested["tool_name"],
                           "schema_digest": "sha256:" + requested["arguments_schema_digest"],
                           "arguments": requested["arguments"]}
                response = {"status": "completed", "result": payload["result"]}
            fixtures.append(Fixture.create(kind=kind, path=path, ordinal=ordinals[path],
                                           request=request, response=response))
            ordinals[path] += 1
    except (KeyError, TypeError, ReplayError) as error:
        raise ReexecutionError("Recorded call cannot become a strict fixture") from error
    if pending:
        raise ReexecutionError("Recorded call has no replayable completion")
    return fixtures


def fixtures_manifest(fixtures: list[Fixture]) -> bytes:
    """The fixture manifest the runner receives: identities and hashes, no payloads.

    Its SHA-256 equals ``FixtureSession.manifest_sha256`` for the same fixtures.
    """
    entries = sorted(({"kind": fixture.kind, "path": list(fixture.path), "ordinal": fixture.ordinal,
                       "request_sha256": hashlib.sha256(fixture.request).hexdigest(),
                       "response_sha256": hashlib.sha256(fixture.response).hexdigest()}
                      for fixture in fixtures), key=lambda entry: (entry["path"], entry["ordinal"]))
    return canonical_bytes({"fixture_version": FIXTURE_VERSION, "model_mode": "recorded",
                            "fixtures": entries})


async def process_reexecution(engine: AsyncEngine, project_id: UUID, job_id: UUID) -> bool:
    queue = JobQueue(engine, timedelta(seconds=30))
    async with project_connection(engine, project_id) as connection:
        row = (await connection.execute(text("""
            SELECT reexecution_requests.id, reexecution_requests.recording_id,
                   reexecution_requests.agent_version_id, reexecution_requests.request,
                   agent_versions.image, agent_versions.adapter, agent_versions.adapter_version,
                   recordings.run_id
            FROM reexecution_requests
            JOIN agent_versions ON agent_versions.id = reexecution_requests.agent_version_id
              AND agent_versions.project_id = reexecution_requests.project_id
            JOIN recordings ON recordings.id = reexecution_requests.recording_id
            WHERE reexecution_requests.project_id = :project AND reexecution_requests.job_id = :job
        """), {"project": project_id, "job": job_id})).mappings().first()
        events = [] if row is None else (await connection.execute(text("""
            SELECT event_type AS type, invocation_id, payload FROM events
            WHERE project_id = :project AND run_id = :run ORDER BY stream_id, sequence
        """), {"project": project_id, "run": row["run_id"]})).mappings().all()
    lease_token = new_uuid7()
    try:
        if row is None:
            raise ReexecutionError("Re-execution request is no longer available")
        fixtures = recorded_fixtures(events)
        session = FixtureSession(fixtures)
    except (ReexecutionError, ReplayError):
        if await queue.acquire_job(project_id, job_id, lease_token) is not None:
            await queue.release(project_id, job_id, lease_token, "recording cannot be replayed")
        return False
    request = ReexecutionRequest.model_validate(row["request"])
    budgets = request.budgets or Budgets()
    seed = request.seed or 0
    details = {
        "reexecution_id": str(row["id"]), "recording_id": str(row["recording_id"]),
        "agent_version_id": str(row["agent_version_id"]), "image_digest": row["image"],
        "adapter": row["adapter"], "adapter_version": row["adapter_version"],
        "model_mode": "recorded", "fixture_policy": "strict", "seed": seed,
        "budgets": {PROVENANCE_BUDGETS[name]: value for name, value in budgets.model_dump().items()},
        "fixtures_hash": "sha256:" + session.manifest_sha256,
    }
    supervised = RecordedRunnerFixtures(session)
    config = SupervisorMessage(config={
        "run_id": str(new_uuid7()), "attempt_id": str(lease_token),
        "model_mode": MODEL_MODE_RECORDED, "budgets": budgets.model_dump(), "seed": seed,
        "fixtures_manifest": fixtures_manifest(fixtures),
    })
    launch = RunnerLaunch(image=row["image"], network_disabled=True, read_only_root=True,
                          no_new_privileges=True, drop_all_capabilities=True,
                          seccomp_enforced=True, uds_only=True, image_environment_verified=True)

    async def execute() -> dict:
        profile = os.environ.get("ANVIL_RUNNER_SECCOMP_PROFILE")
        if not profile:
            raise IsolationUnavailable("Runner seccomp profile is not configured")
        socket_root = Path(os.environ.get("ANVIL_RUNNER_SOCKET_ROOT") or tempfile.gettempdir())
        await run_persisted_recorded_session(
            engine, project_id, launch, socket_root / f"anvil-runner-{lease_token.hex}",
            Path(profile), adapter=row["adapter"], config=config, fixtures=supervised,
            timeout_seconds=budgets.wall_time_seconds,
        )
        # Recorded fixtures are the only source of responses, so nothing is spent.
        return {"outcome": "succeeded", "resources": {**supervised.resources, "spend_micro_usd": 0},
                "fixtures": supervised.evidence}

    evidence = await run_persisted_attempt(engine, queue, project_id, job_id, lease_token,
                                           details, execute)
    return evidence is not None and evidence["outcome"] == "succeeded"
