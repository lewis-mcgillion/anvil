"""Recorded re-execution without a container: capture, fixtures and the runner protocol."""

import asyncio
import hashlib
import importlib.util
import json
import socket
import threading
from pathlib import Path

import pytest

from anvil import AnvilClient, RedactionPolicy, Response
from anvil._types import uuid7
from anvil_server.policy import enforce
from anvil_server.reexecutions import (ReexecutionError, ReexecutionRequest, fixtures_manifest,
                                       manifest_from_provenance, recorded_fixtures)
from anvil_server.replay.fixtures import FixtureSession
from anvil_server.runner_fixtures import FixtureMismatch, RecordedRunnerFixtures
from anvil_server.runner_pb2 import MODEL_MODE_RECORDED, SupervisorMessage
from anvil_server.runner_supervisor import run_recorded_protocol

RUNNER = Path(__file__).resolve().parents[2] / "deploy/containers/runner"
INVOCATION = "0199b167-0000-7000-8000-0000000000a1"


def load(name):
    spec = importlib.util.spec_from_file_location(f"anvil_example_{name}", RUNNER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(RUNNER))
    return load("runner")


def provider(request):
    """Stands in for the production model provider during capture."""
    if not any(message["role"] == "tool" for message in request["messages"]):
        return {"tool_call": {"name": "inventory.lookup", "arguments": {"sku": "ABC-123"}}}
    return {"text": "SKU ABC-123 is in stock."}


def capture(emit, agent, calls, result=None):
    """Run the example agent against production stand-ins, emitting what it did.

    Payloads declare themselves replay-safe; the server's capture policy
    withdraws that when it has to redact anything.
    """

    def call_model(request):
        calls.append("provider")
        emit("model.requested", {"model": request["model"], "request": request})
        response = provider(request)
        emit("model.completed", {"model": request["model"], "response": response,
                                 "usage": {"input_tokens": 10 * len(request["messages"]),
                                           "output_tokens": 5}})
        return response

    def call_tool(name, schema_digest, arguments):
        calls.append("tool")
        emit("tool.requested", {"tool_name": name, "arguments": arguments,
                                "arguments_schema_digest": schema_digest.removeprefix("sha256:")})
        recorded = result or {"sku": arguments["sku"], "available": True}
        emit("tool.completed", {"tool_name": name, "arguments": arguments, "result": recorded})
        return recorded

    return agent.run(call_model, call_tool)


def recorded_events(agent, result=None):
    events, calls = [], []

    def emit(kind, payload):
        stored, _ = enforce(kind, {**payload, "redactions": [], "replay_safe": True})
        events.append({"type": kind, "invocation_id": INVOCATION, "payload": stored})

    capture(emit, agent, calls, result)
    assert calls == ["provider", "tool", "provider"]
    return events


def config(fixtures):
    return SupervisorMessage(config={
        "run_id": "0199b167-0000-7000-8000-0000000000b1", "attempt_id": "attempt",
        "model_mode": MODEL_MODE_RECORDED, "fixtures_manifest": fixtures_manifest(fixtures)})


async def replay(runner, fixtures):
    """Run the container entrypoint's protocol loop against the real supervisor."""
    supervised = RecordedRunnerFixtures(FixtureSession(fixtures))
    host, guest = socket.socketpair()
    failures = []

    def run_guest():
        try:
            runner.serve(guest)
        except Exception as error:  # surfaced through the supervisor's result
            failures.append(error)
        finally:
            guest.close()

    async def persist(batch):
        pytest.fail("the example agent emits no candidate events")

    thread = threading.Thread(target=run_guest)
    thread.start()
    reader, writer = await asyncio.open_unix_connection(sock=host)
    try:
        outcome = await run_recorded_protocol(
            reader, writer, adapter=runner.example_agent.ADAPTER, config=config(fixtures),
            fixtures=supervised, persist_events=persist, timeout_seconds=10)
    finally:
        writer.close()
        await asyncio.to_thread(thread.join, 10)
    assert not failures
    return outcome, supervised


@pytest.mark.asyncio
async def test_runner_replays_a_captured_run_from_fixtures_only(runner):
    fixtures = recorded_fixtures(recorded_events(runner.example_agent))
    assert [fixture.kind for fixture in fixtures] == ["model", "tool", "model"]

    outcome, supervised = await replay(runner, fixtures)

    assert outcome == 1
    assert supervised.resources == {"model_calls": 2, "tool_calls": 1,
                                    "input_tokens": 40, "output_tokens": 10}
    assert supervised.evidence["consumed"] == 3
    assert supervised.evidence["provider_calls"] == 0


class _Accepting:
    """An ingest transport that accepts every batch and keeps what it was sent."""

    def __init__(self):
        self.events = []

    def post(self, path, body, idempotency_key, timeout):
        events = json.loads(body)["events"]
        self.events.extend(events)
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


def sdk_recorded_events(agent, *, tool_helper=False):
    """Capture the example agent with the Python SDK, then the server's capture policy.

    With ``tool_helper`` each tool request goes through ``RunCapture.tool_requested``.
    """
    transport = _Accepting()
    policy = RedactionPolicy(allow=("/request", "/response", "/arguments", "/result"))
    with AnvilClient(transport=transport, redaction=policy) as sdk:
        with sdk.run("example", adapter=agent.ADAPTER, adapter_version=agent.ADAPTER_VERSION,
                     run_id=uuid7(), stream_id=uuid7()) as run:
            def emit(kind, payload):
                if tool_helper and kind == "tool.requested":
                    run.tool_requested(payload["tool_name"], payload["arguments"])
                else:
                    run.emit(kind, payload)

            capture(emit, agent, [])
    events = []
    for event in transport.events:
        stored, _ = enforce(event["type"], event["payload"])
        events.append({"type": event["type"], "invocation_id": event["invocation_id"], "payload": stored})
    return events


@pytest.mark.asyncio
async def test_runner_replays_a_run_captured_with_the_python_sdk(runner):
    """SDK redaction keeps usage counts and generation limits, so its model calls are replay-safe."""
    events = sdk_recorded_events(runner.example_agent)
    model = [event["payload"] for event in events if event["type"].startswith("model.")]
    assert model[0]["request"]["generation"]["max_output_tokens"] == 256
    assert model[1]["usage"] == {"input_tokens": 10, "output_tokens": 5}
    # The server keeps the redactions a client declares, so none here means the SDK declared none.
    assert all("redactions" not in payload and payload["replay_safe"] is True for payload in model)

    outcome, supervised = await replay(runner, recorded_fixtures(events))

    assert outcome == 1
    assert supervised.resources == {"model_calls": 2, "tool_calls": 1,
                                    "input_tokens": 40, "output_tokens": 10}
    assert supervised.evidence["consumed"] == 3
    assert supervised.evidence["provider_calls"] == 0


def test_a_tool_recorded_with_the_sdk_helper_cannot_become_a_fixture(runner):
    """docs/recorded-reexecution.md: `RunCapture.tool_requested` records no
    `arguments_schema_digest`, so its tool calls cannot be served strictly."""
    events = sdk_recorded_events(runner.example_agent, tool_helper=True)
    [requested] = [event["payload"] for event in events if event["type"] == "tool.requested"]
    assert "arguments_schema_digest" not in requested
    with pytest.raises(ReexecutionError, match="cannot become a strict fixture"):
        recorded_fixtures(events)


@pytest.mark.asyncio
async def test_changed_agent_fails_closed_on_the_first_unrecorded_call(runner, monkeypatch):
    fixtures = recorded_events(runner.example_agent)
    monkeypatch.setattr(runner.example_agent, "SYSTEM", "A changed prompt")
    with pytest.raises(FixtureMismatch, match="did not match"):
        await replay(runner, recorded_fixtures(fixtures))


def test_runner_manifest_hash_matches_the_fixture_session(runner):
    fixtures = recorded_fixtures(recorded_events(runner.example_agent))
    assert hashlib.sha256(fixtures_manifest(fixtures)).hexdigest() == \
        FixtureSession(fixtures).manifest_sha256


@pytest.mark.parametrize("change", ["redacted", "failed", "unpaired", "no_usage", "no_digest"])
def test_unreplayable_recordings_are_rejected(runner, change):
    if change == "redacted":
        events = recorded_events(runner.example_agent, {"note": "Bearer abcdefghijklmnop"})
    else:
        events = recorded_events(runner.example_agent)
    if change == "failed":
        events[1] = {**events[1], "type": "model.failed"}
    elif change == "unpaired":
        events = events[:-1]
    elif change == "no_usage":
        events[1] = {**events[1], "payload": {key: value for key, value in events[1]["payload"].items()
                                               if key != "usage"}}
    elif change == "no_digest":
        events[2] = {**events[2], "payload": {key: value for key, value in events[2]["payload"].items()
                                               if key != "arguments_schema_digest"}}
    with pytest.raises(ReexecutionError):
        recorded_fixtures(events)


def test_calls_without_an_invocation_are_rejected(runner):
    events = recorded_events(runner.example_agent)
    events[0] = {**events[0], "invocation_id": None}
    with pytest.raises(ReexecutionError):
        recorded_fixtures(events)


BASE = {"recording_id": "0199b167-0000-7000-8000-0000000000c1",
        "agent_version_id": "0199b167-0000-7000-8000-0000000000c2",
        "model_mode": "recorded", "fixture_matching": "strict", "initial_state": {}}


@pytest.mark.parametrize("change", [
    {"model_mode": "live"}, {"initial_state": {"step": 1}},
    {"fault_plan": {"version": "1", "hash": "sha256:" + "a" * 64}},
    {"provider_profile_id": "0199b167-0000-7000-8000-0000000000c3"},
])
def test_requests_the_runner_cannot_honour_are_unsupported(change):
    assert not ReexecutionRequest.model_validate(BASE).unsupported()
    assert ReexecutionRequest.model_validate({**BASE, **change}).unsupported()


def test_manifest_reports_budgets_in_api_names():
    provenance = {"image_digest": "registry.example/agent@sha256:" + "b" * 64, "adapter": "a",
                  "adapter_version": "1", "model_mode": "recorded",
                  "fixtures_hash": "sha256:" + "c" * 64,
                  "budgets": {"wall_seconds": 30, "model_calls": 0, "max_spend_micro_usd": 0}}
    assert manifest_from_provenance(provenance)["budgets"] == {
        "wall_time_seconds": 30, "max_model_calls": 0, "max_spend_micro_usd": 0}
