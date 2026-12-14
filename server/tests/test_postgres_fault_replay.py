"""A fault scenario through recorded replay, stored in PostgreSQL and read over the API."""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.database import project_connection
from anvil_server.fault_replay import run_fault_scenario
from anvil_server.faults import FaultPlan
from anvil_server.replay.fixtures import Fixture

from test_postgres_admin_contract import OTHER_PROJECT, project_key
from test_postgres_integration import PROJECT, engine, new_uuid7  # noqa: F401

DIGEST = "sha256:" + "a" * 64
REQUEST = {"tool_name": "lookup", "schema_digest": DIGEST, "arguments": {"sku": "A"}}
PLAN = FaultPlan.model_validate({"fault_plan_version": "1", "faults": [
    {"fault_id": "timeout", "fault_type": "tool.timeout",
     "target_invocation_path": "root/lookup/attempt-0", "parameters": {"simulated_latency_ms": 250}},
    {"fault_id": "unreached", "fault_type": "tool.empty_response",
     "target_invocation_path": "root/never/attempt-0", "parameters": {"response": "object"}},
]})


@pytest.mark.asyncio
async def test_fault_scenario_is_stored_and_served_only_as_injected(engine):
    seen = []

    async def agent(session):
        seen.append(session.resolve(request_id="lookup", kind="tool", path=("root", "lookup"),
                                    ordinal=0, request=REQUEST))

    fixture = Fixture.create(kind="tool", path=("root", "lookup"), ordinal=0, request=REQUEST,
                             response={"status": "completed", "result": {"available": True}})
    result = await run_fault_scenario(engine, PROJECT, plan=PLAN, fixtures=[fixture],
                                      agent=agent, seed=11)
    run_id, report_id = result["run_id"], result["report_id"]
    assert seen[0]["status"] == "error" and seen[0]["error"]["type"] == "timeout"

    async with project_connection(engine, PROJECT) as connection:
        stored = (await connection.execute(text("""
            SELECT id, report, report_digest FROM fault_reports
            WHERE project_id = :project AND run_id = :run
        """), {"project": PROJECT, "run": run_id})).mappings().all()
        events = (await connection.execute(text("""
            SELECT event_type, replay_safe, invocation_id, payload FROM events
            WHERE project_id = :project AND run_id = :run ORDER BY sequence
        """), {"project": PROJECT, "run": run_id})).mappings().all()
        run = (await connection.execute(text("""
            SELECT execution_outcome, capture_status, adapter FROM runs
            WHERE project_id = :project AND id = :run
        """), {"project": PROJECT, "run": run_id})).mappings().one()
        manifest = (await connection.execute(text("""
            SELECT manifest FROM recordings WHERE project_id = :project AND run_id = :run
        """), {"project": PROJECT, "run": run_id})).scalar_one()

    assert len(stored) == 1 and stored[0]["id"] == report_id
    assert stored[0]["report"]["mode"] == "fault_injection"
    assert stored[0]["report_digest"] == result["report"].digest
    assert [row["event_type"] for row in events] == ["fault.applied"]
    applied = events[0]
    assert applied["replay_safe"] is False and applied["payload"]["replay_safe"] is False
    assert applied["payload"]["fault_id"] == "timeout"
    assert applied["payload"]["target_invocation_id"] == str(applied["invocation_id"])
    # An injected timeout is evidence, not a production outcome.
    assert dict(run) == {"execution_outcome": "unknown", "capture_status": "sealed_incomplete",
                         "adapter": "fault-replay"}
    assert manifest["execution_outcome"] == "unknown"
    assert manifest["replay_eligibility"] == "ineligible"

    app.state.engine = engine
    reader = await project_key(engine, PROJECT, ["runs:read"])
    outsider = await project_key(engine, OTHER_PROJECT, ["runs:read"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alias = await client.get(f"/v1/runs/{run_id}/fault-reports/{report_id}",
                                 params={"project_id": str(PROJECT)}, headers=reader)
        scoped = await client.get(f"/v1/projects/{PROJECT}/runs/{run_id}/fault-reports/{report_id}",
                                  headers=reader)
        hidden = await client.get(f"/v1/runs/{run_id}/fault-reports/{report_id}",
                                  params={"project_id": str(OTHER_PROJECT)}, headers=outsider)
        missing = await client.get(f"/v1/runs/{run_id}/fault-reports/{new_uuid7()}",
                                   params={"project_id": str(PROJECT)}, headers=reader)
    assert alias.status_code == 200, alias.text
    assert scoped.json() == alias.json()
    body = alias.json()
    assert body["mode"] == "fault_injection"
    assert body["applied_faults"] == [{"fault_id": "timeout", "injected": True}]
    assert body["applied_fault_ids"] == ["timeout"]
    assert body["unreached_fault_ids"] == ["unreached"]
    assert body["all_faults_applied"] is False
    assert body["report_sha256"] == result["report"].digest
    assert hidden.status_code == 404
    assert missing.status_code == 404
