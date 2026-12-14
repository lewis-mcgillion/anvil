import pytest

from anvil_server import fault_replay
from anvil_server.faults import FaultPlan
from anvil_server.faults.evidence import fault_report_payload
from anvil_server.identifiers import new_uuid7
from anvil_server.replay.fixtures import Fixture, ReplayError

DIGEST = "sha256:" + "a" * 64
PLAN = FaultPlan.model_validate({"fault_plan_version": "1", "faults": [
    {"fault_id": "timeout", "fault_type": "tool.timeout",
     "target_invocation_path": "root/lookup/attempt-0", "parameters": {}},
    {"fault_id": "never", "fault_type": "tool.exception",
     "target_invocation_path": "root/never/attempt-0",
     "parameters": {"error_type": "boom", "message": "never reached"}},
]})


def tool(name, result):
    return Fixture.create(kind="tool", path=("root", name), ordinal=0,
                          request={"tool_name": name, "schema_digest": DIGEST, "arguments": {"sku": "A"}},
                          response={"status": "completed", "result": result})


def call(session, name, arguments=None):
    return session.resolve(request_id=name, kind="tool", path=("root", name), ordinal=0,
                           request={"tool_name": name, "schema_digest": DIGEST,
                                    "arguments": arguments or {"sku": "A"}})


@pytest.fixture
def writes(monkeypatch):
    calls = []
    run_id, stream_id = new_uuid7(), new_uuid7()

    async def create_run(engine, project_id, **metadata):
        calls.append(("create_run", metadata))
        return run_id, stream_id

    async def ingest(engine, project_id, run, stream, events):
        calls.append(("ingest", events))

    async def persist(engine, project_id, run, report_id, report):
        calls.append(("persist", report))

    async def seal(engine, project_id, run, acknowledge_incomplete=False):
        calls.append(("seal", acknowledge_incomplete))

    monkeypatch.setattr(fault_replay, "create_run", create_run)
    monkeypatch.setattr(fault_replay, "ingest", ingest)
    monkeypatch.setattr(fault_replay, "persist_fault_report", persist)
    monkeypatch.setattr(fault_replay, "seal_run", seal)
    return calls


@pytest.mark.asyncio
async def test_applied_fault_reaches_agent_and_is_stored_only_as_injected(writes):
    seen = {}

    async def agent(session):
        seen["lookup"] = call(session, "lookup")
        seen["search"] = call(session, "search")

    result = await fault_replay.run_fault_scenario(
        None, new_uuid7(), plan=PLAN, seed=7, agent=agent,
        fixtures=[tool("lookup", {"ok": True}), tool("search", {"hits": 1})])

    assert seen["lookup"] == {"status": "error",
                              "error": {"type": "timeout", "message": "Simulated tool timeout"}}
    assert seen["search"] == {"status": "completed", "result": {"hits": 1}}
    assert [name for name, _ in writes] == ["create_run", "ingest", "persist", "seal"]
    assert writes[0][1]["adapter"] == "fault-replay"
    events = writes[1][1]
    assert [event.type for event in events] == ["fault.applied"]
    assert events[0].replay_safe is False
    assert events[0].payload["fault_id"] == "timeout"
    assert events[0].payload["target_invocation_id"] == str(events[0].invocation_id)
    assert writes[3][1] is True
    payload = fault_report_payload(result["report"])
    assert payload["mode"] == "fault_injection"
    assert payload["applied_faults"] == [{"fault_id": "timeout", "injected": True}]
    assert payload["unreached_fault_ids"] == ["never"]
    assert payload["all_faults_applied"] is False


@pytest.mark.asyncio
async def test_strict_fixture_mismatch_aborts_before_any_write(writes):
    async def agent(session):
        call(session, "lookup", {"sku": "changed"})

    with pytest.raises(ReplayError) as error:
        await fault_replay.run_fault_scenario(
            None, new_uuid7(), plan=PLAN, seed=7, agent=agent, fixtures=[tool("lookup", {"ok": True})])
    assert error.value.code == "FIXTURE_MISMATCH"
    assert writes == []


@pytest.mark.asyncio
async def test_unconsumed_fixture_aborts_before_any_write(writes):
    async def agent(session):
        return None

    with pytest.raises(ReplayError) as error:
        await fault_replay.run_fault_scenario(
            None, new_uuid7(), plan=PLAN, seed=7, agent=agent, fixtures=[tool("lookup", {"ok": True})])
    assert error.value.code == "FIXTURES_UNCONSUMED"
    assert writes == []
