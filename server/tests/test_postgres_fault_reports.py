"""Real PostgreSQL coverage for fault report persistence."""

import pytest

from anvil_server.faults import FaultEngine, FaultPlan
from anvil_server.faults.evidence import (
    fault_report_payload,
    load_fault_report,
    persist_fault_report,
)
from anvil_server.identifiers import new_uuid7
from test_postgres_integration import PROJECT, RUN, engine  # noqa: F401


@pytest.mark.asyncio
async def test_fault_report_round_trip(engine):
    report = FaultEngine(
        FaultPlan.model_validate({"fault_plan_version": "1", "faults": []}), [], seed=1
    ).finish()
    report_id = new_uuid7()

    await persist_fault_report(engine, PROJECT, RUN, report_id, report)

    assert await load_fault_report(engine, PROJECT, RUN, report_id) == fault_report_payload(report)
