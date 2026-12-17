"""Generate an MCP fixture server from a sealed, replay-eligible recording archive.

A re-executed agent keeps its MCP tool names when its server configuration is
replaced under the same name (docs/claude-agent-sdk.md, "Substitution
boundaries"). This module builds the replacement: it verifies a recording
archive exactly as ``POST /imports:verified`` does (one shared function,
:func:`anvil_server.bundles.verify_importable_recording`), accepts it only when it is sealed complete,
replay-eligible and payload-attested, builds the recorded calls of one MCP
server into strict fixtures with the same pairing re-execution uses, and
writes a plan that ``anvil_server.mcp_fixture_server`` serves over stdio.

Nothing here reads, starts or contacts the production MCP server: the plan
holds only recorded data and caller-declared tool schemas, and
:func:`substitute_mcp_servers` drops every production entry unread.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import anvil_schema.canonical
import anvil_server

from .bundles import RecordingPolicyError, verify_importable_recording
from .canonical import CanonicalizationError, canonical_bytes
from .reexecutions import ReexecutionError, recorded_fixtures
from .replay.fixtures import ReplayError
from .replay.mcp import PLAN_VERSION, McpFixtureServer, schema_digest

_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
# The fixture server's package is loaded by explicit path and ``sys.path`` is
# left as ``-I`` sets it, so nothing beside the package in its root (a
# site-packages directory holding stdlib-named backports, say) can shadow the
# standard library, and no other installed ``anvil_server`` is picked up.
# ``anvil_schema`` (the shared canonical form and MCP schema digest) is bound
# to the directory the generator used, as a bare package whose ``__init__``
# is never run: serving needs only its standard-library ``canonical`` module,
# not the package's ``jsonschema`` validators.
_BOOT = ("import sys,types,importlib.util as u;q=types.ModuleType('anvil_schema');q.__path__=[sys.argv[2]];"
         "sys.modules['anvil_schema']=q;p=sys.argv[1]+'/anvil_server';"
         "s=u.spec_from_file_location('anvil_server',p+'/__init__.py',submodule_search_locations=[p]);"
         "m=u.module_from_spec(s);sys.modules['anvil_server']=m;s.loader.exec_module(m);"
         "from anvil_server.mcp_fixture_server import main;raise SystemExit(main(sys.argv[3:]))")


class McpFixtureError(ValueError):
    """A fixture server cannot be generated. Messages hold no recorded payload."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class GeneratedMcpServer:
    server_name: str
    plan_path: Path
    evidence_path: Path
    fixtures_manifest_sha256: str
    config: dict


def _declarations(tools: object) -> list[dict]:
    if type(tools) is not list or not tools or len(tools) > 1024:
        raise McpFixtureError("INVALID_TOOLS", "Expected a bounded list of MCP tool declarations")
    declared, names = [], set()
    for tool in tools:
        if (type(tool) is not dict or not set(tool) <= {"name", "description", "inputSchema"}
                or type(tool.get("name")) is not str or _TOOL_NAME.fullmatch(tool["name"]) is None
                or tool["name"] in names or type(tool.get("inputSchema")) is not dict
                or type(tool.get("description", "")) is not str):
            raise McpFixtureError("INVALID_TOOLS", "Invalid or duplicate MCP tool declaration")
        try:
            digest = schema_digest(tool["inputSchema"])
        except (CanonicalizationError, RecursionError) as error:
            raise McpFixtureError("INVALID_TOOLS", "Tool schema has no canonical form") from error
        names.add(tool["name"])
        declared.append({**tool, "schema_digest": digest})
    return declared


def build_plan(archive: bytes, *, server_name: str, tools: list[dict],
               tool_prefix: str | None = None) -> dict:
    """The fixture plan for one MCP server of a recording.

    ``tools`` are the server's MCP tool declarations (``name``, optional
    ``description``, ``inputSchema``) as the agent version declares them: a
    recording holds only each call's schema digest, and the production server
    is never asked. Recorded calls named ``<tool_prefix><tool>`` (Claude
    Code's ``mcp__<server>__<tool>`` by default) become fixtures in recorded
    request order; other tools' calls belong to other servers.
    """
    if type(server_name) is not str or _SERVER_NAME.fullmatch(server_name) is None:
        raise McpFixtureError("INVALID_SERVER_NAME", "Expected a plain MCP server name")
    declared = _declarations(tools)
    prefix = f"mcp__{server_name}__" if tool_prefix is None else tool_prefix
    try:
        recording, events, _ = verify_importable_recording(archive)
    except RecordingPolicyError as error:
        # The verified-import route refuses this archive too: ingest would
        # have redacted these values, so they must never reach a plan.
        raise McpFixtureError("RECORDING_POLICY_REFUSED",
                              "Recording holds values the server's redaction policy refuses") from error
    except ValueError as error:
        raise McpFixtureError("RECORDING_INVALID", "Recording archive failed verification") from error
    manifest = recording["manifest"]
    if manifest.get("schema_version") != "2":
        # Version 1 manifests attest event metadata only, so recorded results
        # could change after sealing without the archive noticing.
        raise McpFixtureError("RECORDING_NOT_ATTESTED", "Recording does not attest event payloads")
    if (manifest.get("capture_completeness") != "sealed_complete"
            or manifest.get("replay_eligibility") != "eligible"):
        raise McpFixtureError("RECORDING_NOT_REPLAYABLE", "Recording is not sealed and replay-eligible")
    rows, requested = [], {}
    for event in sorted(events, key=lambda item: (str(item.stream_id), item.sequence)):
        if not event.type.startswith("tool."):
            continue
        name = event.payload.get("tool_name")
        if type(name) is not str or not name.startswith(prefix):
            continue
        invocation = str(event.invocation_id) if event.invocation_id else None
        if event.type == "tool.requested":
            requested.setdefault(invocation, len(requested))
        rows.append({"type": event.type, "invocation_id": invocation, "payload": event.payload})
    try:
        fixtures = recorded_fixtures(rows)
    except ReexecutionError as error:
        raise McpFixtureError("RECORDING_NOT_REPLAYABLE",
                              "A recorded call of this server cannot become a strict fixture") from error
    fixtures.sort(key=lambda fixture: requested[fixture.path[0]])
    by_name = {tool["name"]: tool for tool in declared}
    entries = []
    for ordinal, fixture in enumerate(fixtures):
        request, response = json.loads(fixture.request), json.loads(fixture.response)
        if request["tool_name"][len(prefix):] not in by_name:
            raise McpFixtureError("TOOL_UNDECLARED", "A recorded tool of this server has no declaration")
        entries.append({"ordinal": ordinal, "request": request, "response": response})
    plan = {"plan_version": PLAN_VERSION, "server_name": server_name, "tool_prefix": prefix,
            "recording": {"run_id": recording["run_id"], "manifest_sha256": recording["manifest_sha256"],
                          "payload_sha256": manifest["payload_sha256"]},
            "tools": declared, "fixtures": entries}
    try:
        server = McpFixtureServer(plan)
    except ReplayError as error:
        raise McpFixtureError("RECORDING_NOT_REPLAYABLE", "Recorded calls are not valid fixtures") from error
    plan["fixtures_manifest_sha256"] = server.fixtures_manifest_sha256
    server.close()
    return plan


def generate_mcp_fixture_server(archive: bytes, *, server_name: str, tools: list[dict],
                                directory: Path, python: str | None = None,
                                tool_prefix: str | None = None) -> GeneratedMcpServer:
    """Write the plan into ``directory`` and return a stdio MCP configuration that serves it.

    The configuration runs ``python`` (this interpreter by default) in
    isolated mode with only this package and ``anvil_schema.canonical`` on its
    path, pinned to the plan's fixture manifest hash. The server writes
    evidence (what it served and refused, never payloads) next to the plan.
    The plan file is created exclusively with mode 0600; generating the same
    server twice into one directory fails.
    """
    plan = build_plan(archive, server_name=server_name, tools=tools, tool_prefix=tool_prefix)
    directory = Path(directory).resolve()
    plan_path = directory / f"{server_name}.mcp-fixtures.json"
    evidence_path = directory / f"{server_name}.mcp-evidence.json"
    descriptor = os.open(plan_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(canonical_bytes(plan))
    root = str(Path(anvil_server.__file__).resolve().parent.parent)
    shared = str(Path(anvil_schema.canonical.__file__).resolve().parent)
    config = {"type": "stdio", "command": python or sys.executable,
              "args": ["-I", "-c", _BOOT, root, shared, str(plan_path),
                       "--manifest-sha256", plan["fixtures_manifest_sha256"],
                       "--evidence", str(evidence_path)]}
    return GeneratedMcpServer(server_name, plan_path, evidence_path,
                              plan["fixtures_manifest_sha256"], config)


def substitute_mcp_servers(production: Mapping[str, object],
                           generated: Iterable[GeneratedMcpServer]) -> dict:
    """Replace every configured MCP server with its fixture server, under the same name.

    Production entries are dropped without being read. A configured server
    with no fixture server, or a fixture server for a name that is not
    configured, is refused: a replay must not fall back to production.
    """
    servers = {server.server_name: dict(server.config) for server in generated}
    configured = set(production)
    if configured != set(servers):
        missing = sorted(configured - set(servers))
        raise McpFixtureError("SERVER_NOT_SUBSTITUTED",
                              f"MCP servers without a fixture server: {missing}; "
                              f"fixture servers not configured: {sorted(set(servers) - configured)}")
    return servers


def replay_sdk_options(production: Mapping[str, object],
                       generated: Iterable[GeneratedMcpServer]) -> dict:
    """``ClaudeAgentOptions`` keyword arguments for a replay: the required way to run one.

    Substitution covers only the servers in ``production``. Claude Code also
    loads MCP servers from user scope, a project ``.mcp.json``, settings files
    and plugins, under any name, and those are excluded only when no settings
    source is loaded (``setting_sources=[]``) and MCP configuration is strict
    (``strict_mcp_config=True``, the CLI's ``--strict-mcp-config``). Both are
    set here; pass the result unchanged, as
    ``ClaudeAgentOptions(**replay_sdk_options(...), model=..., ...)``, and set
    neither option, nor ``mcp_servers``, anywhere else.
    """
    return {"mcp_servers": substitute_mcp_servers(production, generated),
            "setting_sources": [], "strict_mcp_config": True}


def replay_cli_arguments(production: Mapping[str, object],
                         generated: Iterable[GeneratedMcpServer]) -> list[str]:
    """``claude`` command-line arguments for a replay, equivalent to :func:`replay_sdk_options`.

    Pass them unchanged and add no other ``--mcp-config``, ``--setting-sources``
    or ``--plugin-dir`` argument.
    """
    servers = substitute_mcp_servers(production, generated)
    return ["--strict-mcp-config", "--setting-sources=", "--mcp-config",
            json.dumps({"mcpServers": servers}, sort_keys=True)]
