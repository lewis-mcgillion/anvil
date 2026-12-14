"""Fault reports against real PostgreSQL: persistence, idempotency and project RLS."""

from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from anvil_server.capture import create_run
from anvil_server.database import project_connection
from anvil_server.faults import FaultEngine, FaultPlan, Invocation, MockFixture
from anvil_server.faults.evidence import load_fault_report, persist_fault_report

from test_postgres_integration import PROJECT, engine, new_uuid7  # noqa: F401

OTHER_PROJECT = UUID("0199b167-0000-7000-8000-000000000012")


def _report():
    plan = FaultPlan.model_validate({"fault_plan_version": "1", "faults": [
        {"fault_id": "applied", "fault_type": "tool.timeout",
         "target_invocation_path": "root/lookup", "parameters": {}},
        {"fault_id": "unreached", "fault_type": "tool.empty_response",
         "target_invocation_path": "root/never", "parameters": {"response": "object"}},
    ]})
    request = Invocation.model_validate({"target_invocation_path": "root/lookup",
                                          "tool_name": "lookup", "schema_digest": "a" * 64,
                                          "arguments": {}})
    engine = FaultEngine(plan, [MockFixture(request=request, response={"ok": True})], seed=7)
    engine.invoke(request)
    return engine.finish()


@pytest.mark.asyncio
async def test_fault_report_round_trips_and_is_idempotent(engine):
    run_id, _ = await create_run(engine, PROJECT)
    report, report_id = _report(), new_uuid7()
    await persist_fault_report(engine, PROJECT, run_id, report_id, report)
    await persist_fault_report(engine, PROJECT, run_id, new_uuid7(), report)
    stored = await load_fault_report(engine, PROJECT, run_id, report_id)
    assert stored["applied_fault_ids"] == ["applied"]
    assert stored["unreached_fault_ids"] == ["unreached"]
    assert stored["all_faults_applied"] is False
    assert stored["report_sha256"] == report.digest
    async with project_connection(engine, PROJECT) as connection:
        assert (await connection.execute(text("""
            SELECT count(*) FROM fault_reports WHERE project_id = :project AND run_id = :run
        """), {"project": PROJECT, "run": run_id})).scalar_one() == 1


@pytest.mark.asyncio
async def test_fault_reports_are_isolated_by_project_rls(engine):
    run_id, _ = await create_run(engine, PROJECT)
    report_id = new_uuid7()
    await persist_fault_report(engine, PROJECT, run_id, report_id, _report())
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("SET LOCAL ROLE anvil_test_app"))
        assert (await connection.execute(text(
            "SELECT count(*) FROM fault_reports WHERE id = :id"), {"id": report_id})).scalar_one() == 1
    async with project_connection(engine, OTHER_PROJECT) as connection:
        await connection.execute(text("SET LOCAL ROLE anvil_test_app"))
        assert (await connection.execute(text(
            "SELECT count(*) FROM fault_reports WHERE id = :id"), {"id": report_id})).scalar_one() == 0
    with pytest.raises(DBAPIError):
        async with project_connection(engine, OTHER_PROJECT) as connection:
            await connection.execute(text("SET LOCAL ROLE anvil_test_app"))
            await connection.execute(text("""
                INSERT INTO fault_reports (id, project_id, run_id, report, report_digest)
                VALUES (:id, :project, :run, '{}'::jsonb, :digest)
            """), {"id": new_uuid7(), "project": PROJECT, "run": run_id, "digest": "b" * 64})
