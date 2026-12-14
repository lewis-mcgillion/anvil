"""Run a fault plan through strict recorded replay and store its evidence."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from .capture import create_run, ingest, seal_run
from .events import Event
from .faults import FaultEngine, FaultPlan, FaultReport, Invocation, MockFixture
from .faults.evidence import fault_applied_payload, persist_fault_report
from .identifiers import new_uuid7
from .recorded_execution import execute_recorded_session
from .replay.fixtures import Fixture, FixtureSession


def _invocation(path: tuple[str, ...], ordinal: int, request: dict) -> Invocation:
    return Invocation(
        target_invocation_path="/".join(path) + f"/attempt-{ordinal}",
        tool_name=request["tool_name"],
        schema_digest=request["schema_digest"].removeprefix("sha256:"),
        arguments=request["arguments"],
    )


def _mock(fixture: Fixture) -> MockFixture:
    response = json.loads(fixture.response)
    if response["status"] != "completed":
        raise ValueError("Fault replay requires completed tool fixtures")
    return MockFixture(request=_invocation(fixture.path, fixture.ordinal, json.loads(fixture.request)),
                       response=response["result"])


class FaultReplaySession:
    """Agent-facing session: strict fixture match first, then the fault engine.

    The recorded fixture is always consumed before a fault can change its
    result, so a mismatched request aborts exactly as plain recorded replay does.
    """

    def __init__(self, fixtures: FixtureSession, faults: FaultEngine):
        self._fixtures = fixtures
        self._faults = faults
        self.invocations: dict[str, UUID] = {}

    def resolve(self, *, request_id: str, kind: str, path: tuple[str, ...],
                ordinal: int, request: dict) -> dict:
        recorded = self._fixtures.resolve(
            request_id=request_id, kind=kind, path=path, ordinal=ordinal, request=request,
        )
        if kind != "tool":
            return recorded
        invocation = _invocation(path, ordinal, request)
        result = self._faults.invoke(invocation)
        self.invocations[invocation.target_invocation_path] = new_uuid7()
        if result.error is not None:
            return {"status": "error",
                    "error": {"type": result.error.type, "message": result.error.message}}
        return {"status": "completed", "result": result.response}


async def run_fault_scenario(
    engine: AsyncEngine, project_id: UUID, *, plan: FaultPlan, fixtures: list[Fixture],
    agent: Callable[[FaultReplaySession], Awaitable[None]], seed: int,
) -> dict:
    """Replay ``agent`` against ``fixtures`` with ``plan`` applied, then store the evidence.

    Execution is offline and finishes before anything is written, so an aborted
    replay leaves no rows. The candidate run holds one ``fault.applied`` event
    per applied fault and is sealed incomplete with outcome ``unknown``: an
    injected failure never becomes a ``tool.failed`` event or a failed run.
    """
    faults = FaultEngine(plan, [_mock(item) for item in fixtures if item.kind == "tool"], seed=seed)
    recorded = FixtureSession(fixtures)
    session = FaultReplaySession(recorded, faults)

    async def run(_: FixtureSession) -> None:
        await agent(session)

    await execute_recorded_session(recorded, run)
    report: FaultReport = faults.finish()

    run_id, stream_id = await create_run(engine, project_id, agent_name="fault-injection",
                                         adapter="fault-replay", adapter_version="1")
    applied = [item for item in report.evidence if item.status == "applied"]
    occurred_at = datetime.now(timezone.utc)
    events = []
    for sequence, item in enumerate(applied):
        invocation_id = session.invocations[item.target_invocation_path]
        events.append(Event(
            schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
            sequence=sequence, type="fault.applied", occurred_at=occurred_at,
            invocation_id=invocation_id, payload=fault_applied_payload(item, invocation_id),
            replay_safe=False,
        ))
    if events:
        await ingest(engine, project_id, run_id, stream_id, events)
    report_id = new_uuid7()
    await persist_fault_report(engine, project_id, run_id, report_id, report)
    await seal_run(engine, project_id, run_id, acknowledge_incomplete=True)
    return {"run_id": run_id, "report_id": report_id, "report": report}
