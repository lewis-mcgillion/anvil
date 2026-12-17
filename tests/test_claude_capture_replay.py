"""A Claude Agent SDK adapter capture, sealed and exported, replays through an MCP fixture server.

End to end (ANVIL-451): the pinned Claude Agent SDK (``claude-agent-sdk``
0.2.197, bundled Claude Code 2.1.350) runs the MCP-only sample agent of
``adapters/claude-agent-sdk/tests/capture_driver.py`` under ``ClaudeCapture``
with every built-in tool disabled. Its events take the server's write path
(``apply_policy``), are sealed as the server seals and exported as an archive.
``anvil_server.mcp_fixtures`` generates a fixture server from that archive,
and the agent runs again with ``replay_sdk_options``: it gets the captured
result, and its production MCP server (a network canary, also configured in
user scope and a project ``.mcp.json``) is never contacted. A run that calls a
built-in tool seals ineligible, and the generator refuses it.

Isolation, for the capture and the replay alike: the SDK runs in a subprocess
with an explicit environment (nothing inherited), a fresh HOME and
CLAUDE_CONFIG_DIR, a dummy API key, the scripted model on 127.0.0.1 and
``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1``. HTTP(S)_PROXY points at a local
proxy that refuses and records every request, so any non-local attempt fails
the test. ``ANVIL_CLAUDE_AGENT_SDK_PYTHON`` names a Python with the pinned SDK
installed; the tests skip when it is unset or the SDK there is not the pinned
one. No CI job sets it, so in CI they always skip.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest

from anvil_schema.canonical import tool_schema_digest
from anvil_server.bundles import export_bundle, sealed_summary
from anvil_server.events import Event, apply_policy, validate_batch
from anvil_server.identifiers import new_uuid7
from anvil_server.mcp_fixtures import McpFixtureError, generate_mcp_fixture_server, replay_sdk_options
from anvil_server.sealing import seal

from test_mcp_fixture_replay import (  # noqa: F401 - sdk_python is a fixture
    ADAPTER_TESTS, MCP_TOOL, RUN_TIMEOUT, Sandbox, _final_evidence, scripted, sdk_python)

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_DRIVER = ADAPTER_TESTS / "capture_driver.py"
TOOL = {"name": "lookup", "description": "Look up stock for a SKU.",
        "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}}
PRODUCTION_TEXT = json.dumps({"sku": "A", "available": True, "source": "production"})


def captured(python: str, box: Sandbox, **config) -> dict:
    """Run the sample agent under ``ClaudeCapture`` in the pinned SDK's Python; its events and outcome."""
    path = box.root / "capture.json"
    path.write_text(json.dumps({
        "env": box.env(), "cwd": str(box.work), "prompt": "Is SKU A in stock?", "model": "claude-sonnet-4-5",
        "allowed_tools": [MCP_TOOL], "timeout": RUN_TIMEOUT, "model_chunks": False,
        "paths": [str(ROOT / "sdk" / "python"), str(ROOT / "adapters" / "claude-agent-sdk" / "src")],
        **config}))
    done = subprocess.run([python, "-I", str(CAPTURE_DRIVER), str(path)], cwd=box.work, env=box.env(),
                          capture_output=True, text=True, timeout=RUN_TIMEOUT + 30, stdin=subprocess.DEVNULL)
    if done.returncode == 77:
        pytest.skip(done.stderr.strip())
    assert done.returncode == 0, done.stderr[-3000:]
    box.assert_local_only()
    outcome = json.loads(done.stdout.splitlines()[-1])
    assert outcome["raised"] is None and outcome["errors"] == [], outcome
    return outcome


def sealed_archive(events: list[dict]) -> tuple[dict, bytes]:
    """Store the captured batch as the server does, seal it and export the recording archive."""
    stored = [Event.model_validate(event) for event in events]
    run, stream = stored[0].run_id, stored[0].stream_id
    validate_batch(run, stream, stored)
    stored = apply_policy(stored)
    manifest = seal(str(run), str(new_uuid7()), sealed_summary(stored, "2"),
                    [{"stream_id": str(stream), "terminal": True}], [], schema_version="2")
    manifest["artifacts"] = []
    dumped = [event.model_dump(mode="json") for event in stored]

    def sha(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return manifest, export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": str(run), "manifest": manifest, "events": dumped,
        "manifest_sha256": sha(manifest), "events_sha256": sha(dumped)})


def test_mcp_only_capture_seals_eligible_and_replays_through_the_fixture_server(sdk_python, tmp_path):
    (tmp_path / "capture").mkdir()
    with Sandbox(tmp_path / "capture", {"sku": "A"}) as box:
        outcome = captured(sdk_python, box, tools=[])
        box.assert_production_never_contacted()
    assert outcome["calls"] == ["A"] and outcome["result"]["subtype"] == "success"
    requested = [event for event in outcome["events"] if event["type"] == "tool.requested"]
    assert [event["payload"]["arguments_schema_digest"] for event in requested] == [
        tool_schema_digest(TOOL["inputSchema"])]

    manifest, archive = sealed_archive(outcome["events"])
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["replay_eligibility"] == "eligible"
    assert UUID(manifest["run_id"]).version == 7

    (tmp_path / "replay").mkdir()
    with Sandbox(tmp_path / "replay", {"sku": "A"}) as box:
        box.configure_production()
        generated = generate_mcp_fixture_server(archive, server_name="inventory", tools=[TOOL],
                                                directory=tmp_path / "replay")
        replayed = box.run(sdk_python, replay_sdk_options(box.production(), [generated]))
        box.assert_local_only()
        box.assert_production_never_contacted()
    assert replayed["mcp_servers"] == ["inventory"]
    assert replayed["result"] == {"type": "ResultMessage", "subtype": "success", "is_error": False,
                                  "text": scripted.FINAL_TEXT}
    [received] = replayed["tool_results"]
    assert not received["is_error"]
    first, *_ = box.tool_result_seen_by_model()["content"]
    assert first["type"] == "text" and first["text"].rstrip("\n") == PRODUCTION_TEXT
    evidence = _final_evidence(generated.evidence_path)
    assert evidence["status"] == "finished", evidence
    assert evidence["served"] == evidence["recorded"] == 1 and evidence["mismatches"] == []
    assert evidence["recording"]["run_id"] == manifest["run_id"]


def test_capture_that_uses_a_builtin_tool_seals_ineligible_and_is_refused(sdk_python, tmp_path):
    (tmp_path / "capture").mkdir()
    with Sandbox(tmp_path / "capture", {"file_path": str(tmp_path / "capture" / "work" / "note.txt")}) as box:
        box.model.tool_name = "Read"
        (box.work / "note.txt").write_text("hello\n")
        outcome = captured(sdk_python, box, tools=["Read"], allowed_tools=["Read", MCP_TOOL])
        box.assert_production_never_contacted()
    assert [event["payload"]["tool_name"] for event in outcome["events"]
            if event["type"] == "tool.requested"] == ["Read"]

    manifest, archive = sealed_archive(outcome["events"])
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["replay_eligibility"] == "ineligible"
    with pytest.raises(McpFixtureError) as refused:
        generate_mcp_fixture_server(archive, server_name="inventory", tools=[TOOL], directory=tmp_path)
    assert refused.value.code == "RECORDING_NOT_REPLAYABLE"
