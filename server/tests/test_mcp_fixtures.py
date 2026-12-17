"""MCP fixture server generated from a sealed recording (ANVIL-087).

The server answers ``tools/call`` only from the recording's strictly matched
fixtures (ADR-0005) and fails closed with an explicit mismatch kind for every
call the recording does not hold in that order.
"""

import hashlib
import io
import json
import socket
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from anvil_server.bundles import export_bundle, sealed_summary
from anvil_server.canonical import canonical_bytes
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.mcp_fixture_server import serve
from anvil_server.mcp_fixtures import (McpFixtureError, build_plan, generate_mcp_fixture_server,
                                       replay_cli_arguments, replay_sdk_options,
                                       substitute_mcp_servers)
from anvil_server.policy import enforce
from anvil_server.replay.mcp import McpFixtureServer, schema_digest
from anvil_server.sealing import seal

LOOKUP = {"name": "lookup", "description": "Look up stock for a SKU.",
          "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}},
                          "required": ["sku"]}}
RESERVE = {"name": "reserve", "description": "Reserve a SKU.",
           "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"},
                                                            "count": {"type": "integer"}}}}
TOOLS = [LOOKUP, RESERVE]


def recorded_result(sku):
    return {"content": [{"type": "text", "text": json.dumps({"sku": sku, "available": True})}]}


def lookup(sku, *, tool="mcp__inventory__lookup", schema=LOOKUP, result=None):
    return (tool, {"sku": sku}, schema, result if result is not None else recorded_result(sku))


def recording(calls, *, replay_safe=True, schema_version="2", acknowledge=False, terminal=True,
              outcome=None, mutate=None, tamper=None):
    """A sealed recording archive, built the way the server seals and exports one.

    ``calls`` are ``(tool name, arguments, declared tool, result)``; a result of
    ``FAILED`` records a ``tool.failed`` instead of a completion.
    """
    run, stream = new_uuid7(), new_uuid7()
    rows = [("run.started", None, {"agent": "inventory-agent"})]
    for tool, arguments, declared, result in calls:
        invocation = new_uuid7()
        digest = hashlib.sha256(canonical_bytes(declared["inputSchema"])).hexdigest()
        rows.append(("tool.requested", invocation, {"tool_name": tool, "arguments": arguments,
                                                    "arguments_schema_digest": digest}))
        if result == "FAILED":
            rows.append(("tool.failed", invocation, {"tool_name": tool, "arguments": arguments,
                                                     "error": {"type": "Boom", "message": "x"}}))
        else:
            rows.append(("tool.completed", invocation, {"tool_name": tool, "arguments": arguments,
                                                        "result": result}))
    if terminal:
        rows.append((outcome or "run.completed", None, {}))
    events = []
    for sequence, (kind, invocation, payload) in enumerate(rows):
        stored, _ = enforce(kind, {**payload, "redactions": [], "replay_safe": replay_safe})
        if mutate is not None:
            stored = mutate(kind, stored)
        events.append(Event(schema_version="1", event_id=new_uuid7(), run_id=run, stream_id=stream,
                            sequence=sequence, type=kind, invocation_id=invocation,
                            occurred_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                            payload=stored, replay_safe=stored["replay_safe"]))
    streams = [{"stream_id": str(stream), "terminal": terminal}]
    project = new_uuid7()
    manifest = seal(str(run), str(project), sealed_summary(events, schema_version), streams, [],
                    acknowledge, schema_version=schema_version)
    manifest["artifacts"] = []
    dumped = [event.model_dump(mode="json") for event in events]
    if tamper is not None:
        dumped = tamper(dumped)

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": str(run), "manifest": manifest, "events": dumped,
        "manifest_sha256": digest(manifest), "events_sha256": digest(dumped)})


def server_for(calls, tools=TOOLS, **options):
    return McpFixtureServer(build_plan(recording(calls), server_name="inventory", tools=tools,
                                       **options))


def call(server, name, arguments, *, request_id=1, tool_use_id=None):
    params = {"name": name, "arguments": arguments}
    if tool_use_id is not None:
        params["_meta"] = {"claudecode/toolUseId": tool_use_id}
    return server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                          "params": params})


def mismatch(reply):
    assert "result" not in reply, reply
    return reply["error"]["data"]["anvil_replay_mismatch"]


# Serving recorded results


def test_serves_recorded_results_in_recorded_order_and_finishes():
    server = server_for([lookup("A"), lookup("B")])
    init = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["capabilities"] == {"tools": {}}
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed["result"]["tools"] == TOOLS
    assert call(server, "lookup", {"sku": "A"}, request_id=2)["result"] == recorded_result("A")
    assert call(server, "lookup", {"sku": "B"}, request_id=3)["result"] == recorded_result("B")
    evidence = server.close()
    assert evidence["status"] == "finished"
    assert evidence["served"] == 2 and evidence["mismatches"] == []
    assert evidence["session"]["consumed"] == 2 and evidence["session"]["provider_calls"] == 0
    assert evidence["session"]["fixture_policy"] == "strict"


def test_canonical_arguments_match_regardless_of_key_order_and_number_spelling():
    server = server_for([("mcp__inventory__reserve", {"sku": "A", "count": 2}, RESERVE,
                          {"content": [{"type": "text", "text": "reserved"}]})])
    reply = call(server, "reserve", json.loads('{"count": 2.0, "sku": "A"}'))
    assert reply["result"] == {"content": [{"type": "text", "text": "reserved"}]}
    assert server.close()["status"] == "finished"


@pytest.mark.parametrize("recorded, served", [
    ([{"type": "text", "text": "listed"}], {"content": [{"type": "text", "text": "listed"}]}),
    ("plain", {"content": [{"type": "text", "text": "plain"}]}),
    ({"available": True}, {"content": [{"type": "text", "text": '{"available":true}'}]}),
])
def test_recorded_results_that_are_not_call_tool_results_are_served_as_content(recorded, served):
    server = server_for([lookup("A", result=recorded)])
    assert call(server, "lookup", {"sku": "A"})["result"] == served


def test_other_servers_and_builtin_tool_calls_are_not_this_servers_fixtures():
    server = server_for([("mcp__billing__lookup", {"sku": "Z"}, LOOKUP, recorded_result("Z")),
                         ("Read", {"sku": "Y"}, LOOKUP, recorded_result("Y")),
                         lookup("A")])
    assert call(server, "lookup", {"sku": "A"})["result"] == recorded_result("A")
    assert server.close()["status"] == "finished"


# Fail-closed mismatches: each kind is explicit, aborts the session and is evidence


@pytest.mark.parametrize("calls, kind, code", [
    # A call the recording never made at this point: an extra call after the last one.
    ([("lookup", {"sku": "A"}), ("lookup", {"sku": "A2"})], "unmatched", "FIXTURE_MISSING"),
    # A call for a recorded tool, but a different one than the recording holds next.
    ([("reserve", {"sku": "A"})], "unmatched", "FIXTURE_MISMATCH"),
    # A tool this recording never declared.
    ([("delete_everything", {})], "unmatched", "TOOL_UNDECLARED"),
    # The recording's second call, made first.
    ([("lookup", {"sku": "B"})], "reordered", "FIXTURE_REORDERED"),
    # The same call twice, although the recording made it once.
    ([("lookup", {"sku": "A"}), ("lookup", {"sku": "A"})], "repeated", "FIXTURE_CONSUMED"),
    # The right tool at the right point, with other arguments.
    ([("lookup", {"sku": "C"})], "changed_arguments", "FIXTURE_MISMATCH"),
    ([("lookup", {"sku": "A", "extra": None})], "changed_arguments", "FIXTURE_MISMATCH"),
])
def test_each_mismatch_kind_fails_closed_explicitly(calls, kind, code):
    recorded = [lookup("A"), lookup("B")] if kind != "unmatched" or code != "FIXTURE_MISSING" else [lookup("A")]
    server = server_for(recorded)
    replies = [call(server, name, arguments, request_id=index)
               for index, (name, arguments) in enumerate(calls)]
    *served, failed = replies
    assert all("result" in reply for reply in served)
    reported = mismatch(failed)
    assert reported == {"kind": kind, "code": code, "tool": calls[-1][0], "position": len(served)}
    assert failed["error"]["code"] == -32000
    assert kind in failed["error"]["message"]
    # No recorded payload leaks into the error the agent sees.
    assert "available" not in json.dumps(failed)
    # The session is aborted: even the call the recording expects next now fails.
    after = mismatch(call(server, "lookup", {"sku": "A"}, request_id=99))
    assert after["kind"] == "session_aborted"
    evidence = server.close()
    assert evidence["status"] == "mismatch"
    assert [item["kind"] for item in evidence["mismatches"]] == [kind, "session_aborted"]
    assert evidence["served"] == len(served)


def test_a_repeated_tool_use_identity_is_a_repeated_call():
    server = server_for([lookup("A"), lookup("B")])
    assert "result" in call(server, "lookup", {"sku": "A"}, request_id=1, tool_use_id="toolu_1")
    reported = mismatch(call(server, "lookup", {"sku": "B"}, request_id=2, tool_use_id="toolu_1"))
    assert reported["kind"] == "repeated" and reported["code"] == "REQUEST_REPEATED"


def test_a_changed_tool_schema_is_an_explicit_mismatch():
    changed = {**LOOKUP, "inputSchema": {**LOOKUP["inputSchema"], "required": []}}
    server = server_for([lookup("A")], tools=[changed])
    reported = mismatch(call(server, "lookup", {"sku": "A"}))
    assert reported["kind"] == "schema_changed" and reported["code"] == "FIXTURE_MISMATCH"


def test_recorded_calls_the_agent_never_made_fail_at_close():
    server = server_for([lookup("A"), lookup("B")])
    assert "result" in call(server, "lookup", {"sku": "A"})
    evidence = server.close()
    assert evidence["status"] == "unconsumed"
    assert evidence["mismatches"] == [{"kind": "unconsumed", "code": "FIXTURES_UNCONSUMED",
                                       "tool": None, "position": 1}]


def test_malformed_and_unsupported_requests_get_protocol_errors_without_consuming():
    server = server_for([lookup("A")])
    assert server.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})["error"]["code"] == -32601
    assert server.handle({"jsonrpc": "2.0", "id": 2, "method": "server/discover"})["error"]["code"] == -32601
    assert server.handle(["batch"])["error"]["code"] == -32600
    bad = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": 7}})
    assert bad["error"]["code"] == -32602
    assert server.handle({"jsonrpc": "2.0", "id": 4, "method": "ping"})["result"] == {}
    assert call(server, "lookup", {"sku": "A"})["result"] == recorded_result("A")
    assert server.close()["status"] == "finished"


# Generation refuses anything but a sealed, payload-attested, replay-eligible recording


def _redact_arguments(kind, payload):
    if kind == "tool.requested":
        return {**payload, "arguments": {"sku": "[REDACTED]"}, "redactions": ["/arguments/sku"]}
    return payload


@pytest.mark.parametrize("archive, code", [
    (lambda: recording([lookup("A")], replay_safe=False), "RECORDING_NOT_REPLAYABLE"),
    (lambda: recording([lookup("A")], terminal=False, acknowledge=True), "RECORDING_NOT_REPLAYABLE"),
    (lambda: recording([lookup("A")], schema_version="1"), "RECORDING_NOT_ATTESTED"),
    (lambda: recording([lookup("A", result="FAILED")]), "RECORDING_NOT_REPLAYABLE"),
    (lambda: recording([lookup("A")], mutate=_redact_arguments), "RECORDING_NOT_REPLAYABLE"),
    (lambda: b"not an archive", "RECORDING_INVALID"),
])
def test_generation_refuses_recordings_that_are_not_sealed_and_replay_eligible(archive, code):
    with pytest.raises(McpFixtureError) as raised:
        build_plan(archive(), server_name="inventory", tools=TOOLS)
    assert raised.value.code == code


CREDENTIAL = "sk-ant-api03-" + "A" * 90


def _unredacted_credential_in(kind_to_change, field):
    def mutate(kind, payload):
        if kind != kind_to_change:
            return payload
        if field == "result":
            return {**payload, "result": {"content": [{"type": "text", "text": "ok"}],
                                          "api_key": CREDENTIAL}}
        return {**payload, "arguments": {"sku": "A", "token": CREDENTIAL}}
    return mutate


@pytest.mark.parametrize("kind, field", [("tool.completed", "result"),
                                         ("tool.requested", "arguments")])
def test_generation_refuses_what_the_verified_import_route_refuses(kind, field):
    """A sealed, eligible archive holding a value the server would redact is not served.

    ``POST /imports:verified`` refuses it, because ingest would have redacted
    it and sealed the recording ineligible; generation must refuse it too and
    never write the credential into a plan.
    """
    archive = recording([lookup("A")], mutate=_unredacted_credential_in(kind, field))
    with pytest.raises(McpFixtureError) as raised:
        build_plan(archive, server_name="inventory", tools=TOOLS)
    assert raised.value.code == "RECORDING_POLICY_REFUSED"
    assert CREDENTIAL not in str(raised.value)


def test_generation_and_the_import_route_share_one_import_verification():
    from anvil_server import bundles, mcp_fixtures, routes

    assert mcp_fixtures.verify_importable_recording is bundles.verify_importable_recording
    assert routes.verify_importable_recording is bundles.verify_importable_recording
    archive = recording([lookup("A")], mutate=_unredacted_credential_in("tool.completed", "result"))
    with pytest.raises(bundles.RecordingPolicyError):
        bundles.verify_importable_recording(archive)


def test_generation_refuses_a_recording_whose_results_changed_after_sealing():
    def forge(events):
        for event in events:
            if event["type"] == "tool.completed":
                event["payload"]["result"] = recorded_result("forged")
        return events

    with pytest.raises(McpFixtureError) as raised:
        build_plan(recording([lookup("A")], tamper=forge), server_name="inventory", tools=TOOLS)
    assert raised.value.code == "RECORDING_INVALID"


def test_generation_refuses_recorded_tools_without_a_declaration_and_bad_declarations():
    with pytest.raises(McpFixtureError) as raised:
        build_plan(recording([lookup("A")]), server_name="inventory", tools=[RESERVE])
    assert raised.value.code == "TOOL_UNDECLARED"
    for tools in ([LOOKUP, LOOKUP], [{"name": "lookup"}], [{**LOOKUP, "inputSchema": []}]):
        with pytest.raises(McpFixtureError) as raised:
            build_plan(recording([lookup("A")]), server_name="inventory", tools=tools)
        assert raised.value.code == "INVALID_TOOLS"
    with pytest.raises(McpFixtureError) as raised:
        build_plan(recording([lookup("A")]), server_name="in/ventory", tools=TOOLS)
    assert raised.value.code == "INVALID_SERVER_NAME"


def test_plan_is_deterministic_and_pins_the_shared_fixture_manifest():
    archive = recording([lookup("A"), lookup("B")])
    first = build_plan(archive, server_name="inventory", tools=TOOLS)
    assert build_plan(archive, server_name="inventory", tools=TOOLS) == first
    assert first["fixtures_manifest_sha256"] == McpFixtureServer(first).fixtures_manifest_sha256
    assert [fixture["request"]["arguments"] for fixture in first["fixtures"]] == [{"sku": "A"}, {"sku": "B"}]
    assert first["tools"] == [{**LOOKUP, "schema_digest": schema_digest(LOOKUP["inputSchema"])},
                              {**RESERVE, "schema_digest": schema_digest(RESERVE["inputSchema"])}]


def test_a_plan_altered_after_generation_is_refused():
    plan = build_plan(recording([lookup("A")]), server_name="inventory", tools=TOOLS)
    pinned = plan["fixtures_manifest_sha256"]
    altered = json.loads(json.dumps(plan))
    altered["fixtures"][0]["response"]["result"] = recorded_result("forged")
    with pytest.raises(Exception) as raised:
        McpFixtureServer(altered, expected_manifest_sha256=pinned)
    assert getattr(raised.value, "code", None) == "MANIFEST_MISMATCH"


# Substituting the production configuration


def test_substitution_replaces_every_production_server_without_reading_it(tmp_path):
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    canary = {"type": "http", "url": "http://127.0.0.1:9/production-canary"}
    servers = substitute_mcp_servers({"inventory": canary}, [generated])
    assert servers == {"inventory": generated.config}
    assert "production-canary" not in json.dumps(servers)
    with pytest.raises(McpFixtureError) as raised:
        substitute_mcp_servers({"inventory": canary, "billing": canary}, [generated])
    assert raised.value.code == "SERVER_NOT_SUBSTITUTED"
    assert "production-canary" not in str(raised.value)


def test_replay_options_exclude_every_mcp_server_but_the_fixture_servers(tmp_path):
    """The no-production guarantee is built in, not left to the caller.

    Substitution only covers the mapping it is given; servers in user scope,
    project ``.mcp.json``, settings or plugins are excluded only by loading no
    settings source and by strict MCP configuration, so both helpers set both.
    """
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    canary = {"type": "http", "url": "http://127.0.0.1:9/production-canary"}
    options = replay_sdk_options({"inventory": canary}, [generated])
    assert options == {"mcp_servers": {"inventory": generated.config}, "setting_sources": [],
                       "strict_mcp_config": True}
    arguments = replay_cli_arguments({"inventory": canary}, [generated])
    assert arguments[:2] == ["--strict-mcp-config", "--setting-sources="]
    assert arguments[2] == "--mcp-config"
    assert json.loads(arguments[3]) == {"mcpServers": {"inventory": generated.config}}
    assert len(arguments) == 4
    for helper in (replay_sdk_options, replay_cli_arguments):
        assert "production-canary" not in json.dumps(helper({"inventory": canary}, [generated]))
        with pytest.raises(McpFixtureError) as raised:
            helper({"inventory": canary, "billing": canary}, [generated])
        assert raised.value.code == "SERVER_NOT_SUBSTITUTED"


# The generated stdio process


def _rpc(*messages):
    return "".join(json.dumps(message) + "\n" for message in messages)


def test_generated_stdio_server_answers_from_fixtures_and_writes_evidence(tmp_path):
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    assert generated.plan_path.stat().st_mode & 0o777 == 0o600
    config = generated.config
    assert config["type"] == "stdio" and config["args"][0] == "-I"
    done = subprocess.run([config["command"], *config["args"]], input=_rpc(
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "lookup", "arguments": {"sku": "A"},
                    "_meta": {"claudecode/toolUseId": "toolu_1"}}},
    ), capture_output=True, text=True, timeout=60, env={}, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [0, 1, 2]
    assert replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert replies[2]["result"] == recorded_result("A")
    evidence = json.loads(generated.evidence_path.read_text())
    assert evidence["status"] == "finished" and evidence["served"] == 1
    assert evidence["fixtures_manifest_sha256"] == generated.fixtures_manifest_sha256


def test_the_package_root_never_shadows_the_standard_library(tmp_path):
    """Installed in site-packages, the package root holds stdlib-named backports.

    The boot keeps ``-I`` semantics: the standard library still wins over
    anything beside ``anvil_server`` in its root, and the fixture server is
    the one under that root.
    """
    from pathlib import Path

    import anvil_server

    root = tmp_path / "site-packages"
    root.mkdir()
    (root / "anvil_server").symlink_to(Path(anvil_server.__file__).resolve().parent)
    for shadow in ("json", "enum", "dataclasses", "typing", "hashlib", "argparse"):
        (root / f"{shadow}.py").write_text("raise SystemExit('shadowed the standard library')\n")
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    args = list(generated.config["args"])
    package_root = str(Path(anvil_server.__file__).resolve().parent.parent)
    assert args.count(package_root) == 1
    args[args.index(package_root)] = str(root)
    done = subprocess.run([generated.config["command"], *args], input=_rpc(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "lookup", "arguments": {"sku": "A"}}},
    ), capture_output=True, text=True, timeout=60, env={}, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert "shadowed" not in done.stderr
    assert json.loads(done.stdout.splitlines()[0])["result"] == recorded_result("A")


def test_the_stdio_server_digests_schemas_with_the_generators_shared_definition(tmp_path):
    """The schema digest has one definition, ``anvil_schema.canonical``. The
    boot loads that module from the directory the generator used, never an
    ``anvil_schema`` installed elsewhere, and without the package's
    ``__init__`` or its ``jsonschema`` validators, so serving stays
    standard-library only.

    The shared directory handed to the boot is a copy whose ``__init__`` and
    a sibling ``jsonschema`` refuse to load, so a boot that imported the
    package normally from there fails. The boot also runs under a wrapper
    that reports, at exit, whether ``jsonschema`` was imported and whether
    ``anvil_schema`` is a normally imported package, so a boot that imported
    them from anywhere on the default path fails too."""
    import shutil
    from pathlib import Path

    import anvil_server
    import anvil_schema.canonical

    def poisoned(directory, *names):
        directory.mkdir()
        for name in names:
            (directory / name).mkdir()
            (directory / name / "__init__.py").write_text(f"raise SystemExit('loaded a foreign {name}')\n")
        return directory

    root = poisoned(tmp_path / "site-packages", "anvil_schema", "jsonschema")
    (root / "anvil_server").symlink_to(Path(anvil_server.__file__).resolve().parent)
    shared_parent = poisoned(tmp_path / "shared", "anvil_schema", "jsonschema")
    shutil.copy(anvil_schema.canonical.__file__, shared_parent / "anvil_schema" / "canonical.py")
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    args = list(generated.config["args"])
    shared = str(Path(anvil_schema.canonical.__file__).resolve().parent)
    package_root = str(Path(anvil_server.__file__).resolve().parent.parent)
    assert args[:2] == ["-I", "-c"] and shared in args and package_root in args
    args[args.index(package_root)] = str(root)
    args[args.index(shared)] = str(shared_parent / "anvil_schema")
    args[2] = (
        "import atexit,sys\n"
        "def report():\n"
        "    loaded=sorted(n for n in sys.modules if n.split('.')[0]=='jsonschema')\n"
        "    package=getattr(sys.modules.get('anvil_schema'),'__file__',None)\n"
        "    sys.stderr.write('BOOT-MODULES jsonschema=%r anvil_schema_init=%r\\n' % (loaded, package))\n"
        "atexit.register(report)\n"
        f"exec(compile({args[2]!r}, '<boot>', 'exec'))\n"
    )
    done = subprocess.run([generated.config["command"], *args], input=_rpc(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "lookup", "arguments": {"sku": "A"}}},
    ), capture_output=True, text=True, timeout=60, env={"PYTHONPATH": str(root)}, cwd=shared_parent)
    assert done.returncode == 0, done.stderr
    assert "foreign" not in done.stderr
    assert "BOOT-MODULES jsonschema=[] anvil_schema_init=None" in done.stderr, done.stderr
    assert json.loads(done.stdout.splitlines()[0])["result"] == recorded_result("A")


def test_schema_digest_is_the_shared_capture_definition():
    """Capture adapters record ``arguments_schema_digest`` with the same function."""
    from anvil_schema import canonical as shared

    from anvil_server import canonical
    from anvil_server.replay.mcp import schema_digest

    for tool in TOOLS:
        assert schema_digest(tool["inputSchema"]) == "sha256:" + shared.tool_schema_digest(tool["inputSchema"])
    assert canonical.CanonicalizationError is shared.CanonicalizationError
    assert canonical.canonical_bytes is shared.canonical_bytes


def test_stdio_server_refuses_to_start_when_the_plan_on_disk_changed(tmp_path):
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    plan = json.loads(generated.plan_path.read_text())
    plan["fixtures"][0]["response"]["result"] = recorded_result("forged")
    generated.plan_path.write_text(json.dumps(plan))
    config = generated.config
    done = subprocess.run([config["command"], *config["args"]], input="", capture_output=True,
                          text=True, timeout=60, env={}, cwd=tmp_path)
    assert done.returncode != 0
    assert "MANIFEST_MISMATCH" in done.stderr


def test_serving_never_opens_a_socket_or_starts_a_process(tmp_path, monkeypatch):
    """Answering every call from fixtures needs no network or process capability."""
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError("the fixture server tried to reach the network or start a process")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    stdin = io.StringIO(_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "lookup", "arguments": {"sku": "A"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "lookup", "arguments": {"sku": "A"}}},
    ))
    stdout = io.StringIO()
    assert serve(generated.plan_path, manifest_sha256=generated.fixtures_manifest_sha256,
                 evidence_path=generated.evidence_path, stdin=stdin, stdout=stdout) == 0
    first, second = (json.loads(line) for line in stdout.getvalue().splitlines())
    assert first["result"] == recorded_result("A")
    assert mismatch(second)["kind"] == "repeated"
    assert json.loads(generated.evidence_path.read_text())["status"] == "mismatch"


def test_oversized_request_line_aborts_without_consuming(tmp_path):
    generated = generate_mcp_fixture_server(recording([lookup("A")]), server_name="inventory",
                                            tools=TOOLS, directory=tmp_path)
    stdout = io.StringIO()
    huge = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "lookup", "arguments": {"sku": "A" * (9 * 1024 * 1024)}}})
    assert serve(generated.plan_path, manifest_sha256=generated.fixtures_manifest_sha256,
                 evidence_path=generated.evidence_path, stdin=io.StringIO(huge + "\n"),
                 stdout=stdout) == 0
    assert json.loads(stdout.getvalue())["error"]["code"] == -32600
    evidence = json.loads(generated.evidence_path.read_text())
    assert evidence["status"] == "mismatch" and evidence["served"] == 0
