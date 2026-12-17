"""A re-executed Claude agent gets recorded MCP results from a generated fixture server.

End to end (ANVIL-087): a sealed, replay-eligible recording archive becomes a
fixture server with ``anvil_server.mcp_fixtures``; the pinned Claude Agent SDK
(``claude-agent-sdk`` 0.2.197, bundled Claude Code 2.1.350) runs an agent
against the scripted local model from ``adapters/claude-agent-sdk/tests``, with
its production MCP configuration substituted by the fixture server.

Production servers are network canaries: MCP-over-HTTP endpoints on 127.0.0.1
that record every connection, one per placement. The agent's own
``mcp_servers`` name ``inventory``; user scope and a project ``.mcp.json``
each configure ``inventory`` too, plus a name of their own that substitution
never sees (``inventory_user``, ``inventory_project``) and one differing only
in case (``Inventory``, ``INVENTORY``).
The agent runs with ``replay_sdk_options``, the required way to run a replay,
and any connection to any canary fails the test. Control runs show that each
canary is reached when nothing excludes it: the agent's server without
substitution, and the user-scope and project servers when ``setting_sources``
(and strict MCP configuration) are left unset.

Isolation: the SDK runs in a subprocess with an explicit environment (nothing
inherited), a fresh HOME and CLAUDE_CONFIG_DIR, a dummy API key, a scripted
model on 127.0.0.1 and ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1``.
HTTP(S)_PROXY points at a local proxy that refuses and records every request,
so any non-local attempt fails the test. ``ANVIL_CLAUDE_AGENT_SDK_PYTHON``
names a Python with the pinned SDK installed. The tests skip when it is unset,
and when the driver exits 77 there: ``claude-agent-sdk`` is not installed, is
not 0.2.197, has no bundled ``claude`` CLI for the platform, or bundles a CLI
other than 2.1.350. No CI job sets the variable, so in CI these tests always
skip; run them by hand with the adapter's lock installed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from anvil_server.bundles import export_bundle, sealed_summary
from anvil_server.canonical import canonical_bytes
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.mcp_fixtures import (generate_mcp_fixture_server, replay_cli_arguments,
                                       replay_sdk_options)
from anvil_server.policy import enforce
from anvil_server.sealing import seal

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_TESTS = ROOT / "adapters" / "claude-agent-sdk" / "tests"
DRIVER = ADAPTER_TESTS / "fixture_replay_driver.py"
MODEL = "claude-sonnet-4-5"
MCP_TOOL = "mcp__inventory__lookup"
TOOL = {"name": "lookup", "description": "Look up stock for a SKU.",
        "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}},
                        "required": ["sku"]}}
RECORDED_TEXT = json.dumps({"sku": "A", "available": True, "source": "recorded"})
RUN_TIMEOUT = 180
# Claude Code merges scopes by name (project over user), so each scope's other
# and case-different names are its own, or one scope would hide the other.
SCOPED_NAMES = {"user": ("inventory", "inventory_user", "Inventory"),
                "project": ("inventory", "inventory_project", "INVENTORY")}
CANARY_PLACEMENTS = ("agent:inventory", *(f"{scope}:{name}" for scope, names in SCOPED_NAMES.items()
                                          for name in names))


def _scripted_model():
    spec = importlib.util.spec_from_file_location("anvil_casdk_scripted_model",
                                                  ADAPTER_TESTS / "scripted_model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scripted = _scripted_model()


@pytest.fixture(scope="module")
def sdk_python() -> str:
    python = os.environ.get("ANVIL_CLAUDE_AGENT_SDK_PYTHON")
    if not python:
        pytest.skip("ANVIL_CLAUDE_AGENT_SDK_PYTHON is unset; set it to a Python with "
                    "claude-agent-sdk 0.2.197 and its bundled Claude Code 2.1.350")
    return python


class NetworkCanary:
    """The 'production' MCP endpoint. Records every connection and answers nothing useful."""

    def __init__(self) -> None:
        self.connections: list[str] = []
        self._socket = socket.create_server(("127.0.0.1", 0))
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._socket.getsockname()[1]}/mcp"

    def __enter__(self) -> "NetworkCanary":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._socket.close()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(5)
                try:
                    self.connections.append(connection.recv(4096).split(b"\r\n", 1)[0].decode(errors="replace"))
                    connection.sendall(b"HTTP/1.1 503 Service Unavailable\r\ncontent-length: 0\r\n\r\n")
                except OSError:
                    self.connections.append("<no request line>")


def sealed_recording(sku: str = "A") -> bytes:
    """The archive of a run whose agent called the production lookup tool once, sealed as the server seals."""
    run, stream, invocation = new_uuid7(), new_uuid7(), new_uuid7()
    digest = hashlib.sha256(canonical_bytes(TOOL["inputSchema"])).hexdigest()
    result = {"content": [{"type": "text", "text": RECORDED_TEXT}]}
    rows = [("run.started", None, {"agent": "inventory-agent"}),
            ("tool.requested", invocation, {"tool_name": MCP_TOOL, "arguments": {"sku": sku},
                                            "arguments_schema_digest": digest}),
            ("tool.completed", invocation, {"tool_name": MCP_TOOL, "arguments": {"sku": sku},
                                            "result": result}),
            ("run.completed", None, {})]
    events = []
    for sequence, (kind, call, payload) in enumerate(rows):
        stored, _ = enforce(kind, {**payload, "redactions": [], "replay_safe": True})
        events.append(Event(schema_version="1", event_id=new_uuid7(), run_id=run, stream_id=stream,
                            sequence=sequence, type=kind, invocation_id=call, payload=stored,
                            occurred_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                            replay_safe=stored["replay_safe"]))
    manifest = seal(str(run), str(new_uuid7()), sealed_summary(events, "2"),
                    [{"stream_id": str(stream), "terminal": True}], [], schema_version="2")
    manifest["artifacts"] = []
    assert manifest["replay_eligibility"] == "eligible"
    dumped = [event.model_dump(mode="json") for event in events]

    def sha(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": str(run), "manifest": manifest, "events": dumped,
        "manifest_sha256": sha(manifest), "events_sha256": sha(dumped)})


class Sandbox:
    def __init__(self, root: Path, tool_input: dict) -> None:
        self.root = root
        self.home, self.config, self.work = root / "home", root / "config", root / "work"
        for path in (self.home, self.config, self.work):
            path.mkdir()
        self.model = scripted.ScriptedModel(MCP_TOOL, tool_input)
        self.proxy = scripted.RefusingProxy()
        # One canary per placement, so a failure names what was contacted.
        self.canaries = {placement: NetworkCanary() for placement in CANARY_PLACEMENTS}

    def __enter__(self) -> "Sandbox":
        self.model.__enter__()
        self.proxy.__enter__()
        for canary in self.canaries.values():
            canary.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        for canary in self.canaries.values():
            canary.__exit__(*exc)
        self.proxy.__exit__(*exc)
        self.model.__exit__(*exc)

    def _servers(self, scope: str) -> dict:
        return {name: {"type": "http", "url": self.canaries[f"{scope}:{name}"].url}
                for name in SCOPED_NAMES[scope]}

    def production(self) -> dict:
        """The agent's own MCP configuration: what substitution replaces."""
        return {"inventory": {"type": "http", "url": self.canaries["agent:inventory"].url}}

    def configure_production(self) -> None:
        """Put production servers where a real setup would: user scope and project ``.mcp.json``.

        Each scope has the agent's server name, another name and a name that
        differs only in case; substitution never sees any of them.
        """
        (self.config / ".claude.json").write_text(json.dumps({"mcpServers": self._servers("user")}))
        (self.config / "settings.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
        (self.work / ".mcp.json").write_text(json.dumps({"mcpServers": self._servers("project")}))

    def contacted(self) -> dict[str, list[str]]:
        return {placement: canary.connections for placement, canary in self.canaries.items()
                if canary.connections}

    def assert_production_never_contacted(self) -> None:
        assert self.contacted() == {}, f"production MCP servers were contacted: {sorted(self.contacted())}"

    def env(self) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join(p for p in ("/usr/local/bin", "/usr/bin", "/bin") if Path(p).is_dir()),
            "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config), "TMPDIR": str(self.root),
            "LANG": "C.UTF-8", "ANTHROPIC_BASE_URL": self.model.url,
            "ANTHROPIC_API_KEY": "scripted-dummy-key",
            "HTTPS_PROXY": self.proxy.url, "HTTP_PROXY": self.proxy.url, "NO_PROXY": "127.0.0.1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
            "ENABLE_TOOL_SEARCH": "false",
        }

    def run(self, python: str, options: dict | None = None, *, cli_arguments: list | None = None) -> dict:
        """Run the agent through the SDK with ``options`` (``replay_sdk_options``),
        or through the bundled CLI with ``cli_arguments`` (``replay_cli_arguments``)."""
        config = self.root / "driver.json"
        mode = {"options": options} if cli_arguments is None else {"cli_arguments": cli_arguments}
        config.write_text(json.dumps({
            "env": self.env(), "cwd": str(self.work), "prompt": "Is SKU A in stock?",
            "model": MODEL, **mode, "allowed_tools": [MCP_TOOL], "timeout": RUN_TIMEOUT,
        }))
        done = subprocess.run([python, "-I", str(DRIVER), str(config)], cwd=self.work, env=self.env(),
                              capture_output=True, text=True, timeout=RUN_TIMEOUT + 30,
                              stdin=subprocess.DEVNULL)
        if done.returncode == 77:
            pytest.skip(done.stderr.strip())
        assert done.returncode == 0, done.stderr[-3000:]
        return json.loads(done.stdout.splitlines()[-1])

    def assert_local_only(self) -> None:
        """Fail, never skip, on any attempt to reach a non-local host."""
        hosts = sorted({_proxy_target(line) for line in self.proxy.attempts})
        assert not hosts, f"isolation failure: non-local attempts to {hosts}: {self.proxy.attempts}"

    def tool_result_seen_by_model(self) -> dict:
        blocks = [block for request in self.model.requests for message in request.get("messages", [])
                  if message.get("role") == "user" and isinstance(message.get("content"), list)
                  for block in message["content"] if block.get("type") == "tool_result"]
        assert len({block["tool_use_id"] for block in blocks}) == 1, blocks
        return blocks[-1]


def _proxy_target(request_line: str) -> str:
    parts = request_line.split()
    target = parts[1] if len(parts) > 1 else request_line
    match = re.match(r"(?:[a-z]+://)?([^/]+)", target)
    return match.group(1) if match else target


def _final_evidence(path: Path) -> dict:
    """The fixture server writes final evidence when Claude Code closes it."""
    deadline = time.monotonic() + 15
    while True:
        evidence = json.loads(path.read_text())
        if evidence["status"] != "running" or time.monotonic() > deadline:
            return evidence
        time.sleep(0.1)


def _text(block: dict) -> str:
    content = block["content"]
    if isinstance(content, str):
        return content
    return "".join(item.get("text", "") for item in content)


def test_reexecuted_agent_gets_recorded_results_and_never_reaches_production(sdk_python, tmp_path):
    with Sandbox(tmp_path, {"sku": "A"}) as box:
        box.configure_production()
        generated = generate_mcp_fixture_server(sealed_recording("A"), server_name="inventory",
                                                tools=[TOOL], directory=tmp_path)
        outcome = box.run(sdk_python, replay_sdk_options(box.production(), [generated]))
        box.assert_local_only()
        box.assert_production_never_contacted()
    assert outcome["mcp_servers"] == ["inventory"]
    assert outcome["result"] == {"type": "ResultMessage", "subtype": "success", "is_error": False,
                                 "text": scripted.FINAL_TEXT}
    [received] = outcome["tool_results"]
    assert received["tool_use_id"] == "toolu_scripted_1" and not received["is_error"]
    # Claude Code ends the text with a newline and appends its own reminder block.
    first, *_ = box.tool_result_seen_by_model()["content"]
    assert first["type"] == "text" and first["text"].rstrip("\n") == RECORDED_TEXT
    evidence = _final_evidence(generated.evidence_path)
    assert evidence["status"] == "finished", evidence
    assert evidence["served"] == 1 and evidence["mismatches"] == []
    assert evidence["session"]["provider_calls"] == 0
    assert evidence["fixtures_manifest_sha256"] == generated.fixtures_manifest_sha256


def test_reexecuted_agent_with_changed_arguments_gets_an_explicit_mismatch(sdk_python, tmp_path):
    with Sandbox(tmp_path, {"sku": "B"}) as box:
        box.configure_production()
        generated = generate_mcp_fixture_server(sealed_recording("A"), server_name="inventory",
                                                tools=[TOOL], directory=tmp_path)
        outcome = box.run(sdk_python, replay_sdk_options(box.production(), [generated]))
        box.assert_local_only()
        box.assert_production_never_contacted()
    assert outcome["mcp_servers"] == ["inventory"]
    [received] = outcome["tool_results"]
    assert received["is_error"]
    seen = box.tool_result_seen_by_model()
    assert seen.get("is_error") is True
    assert "fixture mismatch: changed_arguments (FIXTURE_MISMATCH)" in _text(seen)
    assert "available" not in _text(seen)
    evidence = _final_evidence(generated.evidence_path)
    assert evidence["status"] == "mismatch"
    assert evidence["mismatches"] == [{"kind": "changed_arguments", "code": "FIXTURE_MISMATCH",
                                       "tool": "lookup", "position": 0}]


def test_cli_with_replay_arguments_gets_recorded_results_and_never_reaches_production(sdk_python,
                                                                                    tmp_path):
    with Sandbox(tmp_path, {"sku": "A"}) as box:
        box.configure_production()
        generated = generate_mcp_fixture_server(sealed_recording("A"), server_name="inventory",
                                                tools=[TOOL], directory=tmp_path)
        outcome = box.run(sdk_python, cli_arguments=replay_cli_arguments(box.production(), [generated]))
        box.assert_local_only()
        box.assert_production_never_contacted()
    assert outcome["mcp_servers"] == ["inventory"]
    assert outcome["result"] == {"type": "ResultMessage", "subtype": "success", "is_error": False,
                                 "text": scripted.FINAL_TEXT}
    first, *_ = box.tool_result_seen_by_model()["content"]
    assert first["type"] == "text" and first["text"].rstrip("\n") == RECORDED_TEXT
    evidence = _final_evidence(generated.evidence_path)
    assert evidence["status"] == "finished" and evidence["served"] == 1, evidence


def test_control_without_substitution_the_network_canary_is_reached(sdk_python, tmp_path):
    """Shows the canary detects contact: the agent's server, not substituted, is reached."""
    with Sandbox(tmp_path, {"sku": "A"}) as box:
        box.configure_production()
        box.run(sdk_python, {"mcp_servers": box.production(), "setting_sources": [],
                             "strict_mcp_config": True})
        box.assert_local_only()
        assert set(box.contacted()) == {"agent:inventory"}, box.contacted()


def test_control_with_setting_sources_unset_user_and_project_servers_are_reached(sdk_python, tmp_path):
    """Shows the user-scope and project canaries detect contact.

    Substituted, but run without what ``replay_sdk_options`` adds, Claude Code
    loads user scope and project ``.mcp.json`` and contacts the servers there
    whose names substitution never saw. The replay tests above would fail.
    """
    with Sandbox(tmp_path, {"sku": "A"}) as box:
        box.configure_production()
        generated = generate_mcp_fixture_server(sealed_recording("A"), server_name="inventory",
                                                tools=[TOOL], directory=tmp_path)
        options = replay_sdk_options(box.production(), [generated])
        del options["setting_sources"], options["strict_mcp_config"]
        outcome = box.run(sdk_python, options)
        box.assert_local_only()
        contacted = set(box.contacted())
    assert {"inventory_user", "Inventory", "inventory_project", "INVENTORY"} <= set(outcome["mcp_servers"])
    assert {"user:inventory_user", "user:Inventory", "project:inventory_project",
            "project:INVENTORY"} <= contacted, contacted
    assert "agent:inventory" not in contacted
