"""Run bounded fault plans against recorded tool fixtures."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import UUID

from .capture import create_run, ingest
from .events import Event
from .faults import FaultEngine, FaultPlan, Invocation, MockFixture
from .faults.evidence import fault_applied_payload, persist_fault_report
from .identifiers import new_uuid7
from .recorded_execution import execute_recorded_session
from .replay.fixtures import Fixture, FixtureSession


class FaultReplaySession:
    """The agent-facing session which consumes and then mutates each fixture."""

    def __init__(self, session: FixtureSession, engine: FaultEngine):
        self._session = session
        self._engine = engine
        self.invocations: dict[str, UUID] = {}

    def resolve(self, *, request_id: str, kind: str, path: tuple[str, ...],
                ordinal: int, request: dict) -> dict:
        recorded = self._session.resolve(
            request_id=request_id, kind=kind, path=path, ordinal=ordinal, request=request,
        )
        if kind != "tool":
            return recorded
        target = "/".join(path) + f"/attempt-{ordinal}"
        invocation_id = new_uuid7()
        result = self._engine.invoke(Invocation(
            target_invocation_path=target,
            tool_name=request["tool_name"],
            schema_digest=request["schema_digest"].removeprefix("sha256:"),
            arguments=request["arguments"],
        ))
        self.invocations[target] = invocation_id
        if result.error is not None:
            return {"status": "error", "error": {
                "type": result.error.type, "message": result.error.message,
            }}
        return {"status": "completed", "result": result.response}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


async def run_fault_scenario(
    engine,
    project_id: UUID,
    *,
    plan: FaultPlan,
    fixtures: list[Fixture],
    agent: Callable[[FaultReplaySession], Awaitable[None]],
    seed: int,
) -> dict:
    tool_fixtures = []
    for fixture in fixtures:
        if fixture.kind != "tool":
            continue
        request = json.loads(fixture.request)
        response = json.loads(fixture.response)
        if response["status"] != "completed":
            raise ValueError("Fault replay requires completed tool fixtures")
        target = "/".join(fixture.path) + f"/attempt-{fixture.ordinal}"
        tool_fixtures.append(MockFixture(
            request=Invocation(
                target_invocation_path=target,
                tool_name=request["tool_name"],
                schema_digest=request["schema_digest"].removeprefix("sha256:"),
                arguments=request["arguments"],
            ),
            response=response["result"],
        ))
    fault_engine = FaultEngine(plan, tool_fixtures, seed=seed)
    session = FixtureSession(fixtures)
    wrapper = FaultReplaySession(session, fault_engine)
    run_id, stream_id = await create_run(
        engine, project_id, agent_name="fault-injection", adapter="fault-replay",
        adapter_version="1",
    )
    await execute_recorded_session(session, agent_wrapper(agent, wrapper))
    report = fault_engine.finish()
    sequence = 0
    for evidence in report.evidence:
        if evidence.status != "applied":
            continue
        event = Event(
            schema_version="1", event_id=new_uuid7(), run_id=run_id,
            stream_id=stream_id, sequence=sequence, type="fault.applied",
            occurred_at=datetime.now(timezone.utc),
            invocation_id=wrapper.invocations[evidence.target_invocation_path],
            payload=fault_applied_payload(
                evidence, wrapper.invocations[evidence.target_invocation_path],
            ),
            replay_safe=False,
        )
        await ingest(engine, project_id, run_id, stream_id, [event])
        sequence += 1
    report_id = new_uuid7()
    await persist_fault_report(engine, project_id, run_id, report_id, report)
    return {"run_id": run_id, "report_id": report_id, "report": report}


def agent_wrapper(agent, wrapper):
    async def run(_session):
        await agent(wrapper)
    return run
