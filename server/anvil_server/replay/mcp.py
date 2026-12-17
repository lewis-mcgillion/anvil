"""MCP tool calls answered only from strictly matched recorded fixtures.

``anvil_server.mcp_fixtures`` generates the plan this handler serves from a
sealed, replay-eligible recording, and ``anvil_server.mcp_fixture_server``
carries its JSON-RPC over stdio. The handler does no I/O: it opens no socket,
starts no process and holds no route to the recorded MCP server, so a
re-executed agent cannot reach production through it.

Every ``tools/call`` goes through one :class:`FixtureSession` (ADR-0005): the
logical invocation path is the server's branch ``("mcp", <server name>)``,
the ordinal is the call's position in recorded request order, and the request
is the canonical tool name, schema digest and arguments. The first call the
session refuses aborts it; that call and every later one get a JSON-RPC error
naming the mismatch kind, and nothing recorded is served again.
"""

from __future__ import annotations

import json

from ..canonical import canonical_bytes, tool_schema_digest
from .fixtures import Fixture, FixtureSession, ReplayError, _request

PLAN_VERSION = "1"
EVIDENCE_VERSION = "1"
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MISMATCH_ERROR = -32000

_KINDS = {
    "REQUEST_REPEATED": "repeated",
    "FIXTURE_CONSUMED": "repeated",
    "FIXTURE_REORDERED": "reordered",
    "FIXTURE_MISSING": "unmatched",
}


def branch(server_name: str) -> tuple[str, ...]:
    """The logical invocation path every call to one fixture server shares."""
    return ("mcp", server_name)


def schema_digest(input_schema: dict) -> str:
    """The fixture request's ``schema_digest``: ``sha256:`` and the shared MCP
    tool schema digest (``anvil_schema.canonical.tool_schema_digest``, which
    ``anvil_server.canonical`` re-exports), the value a capture records as
    ``arguments_schema_digest``."""
    return "sha256:" + tool_schema_digest(input_schema)


def served_result(result: object) -> dict:
    """The MCP ``CallToolResult`` for a recorded tool result, never synthesized beyond framing.

    A recorded ``CallToolResult`` (an object with a ``content`` list) is served
    unchanged and a recorded list of content blocks becomes its ``content``.
    Any other value is served as one text block: a string as it is, anything
    else as its RFC 8785 JSON.
    """
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return result
    if (isinstance(result, list) and result
            and all(isinstance(block, dict) and isinstance(block.get("type"), str) for block in result)):
        return {"content": result}
    text = result if isinstance(result, str) else canonical_bytes(result).decode()
    return {"content": [{"type": "text", "text": text}]}


class _Mismatch(Exception):
    def __init__(self, kind: str, code: str, tool: str | None, position: int):
        super().__init__(kind)
        self.record = {"kind": kind, "code": code, "tool": tool, "position": position}


class McpFixtureServer:
    """JSON-RPC handling for one generated plan. Not thread-safe: serve one stream."""

    def __init__(self, plan: dict, *, expected_manifest_sha256: str | None = None):
        if type(plan) is not dict or plan.get("plan_version") != PLAN_VERSION:
            raise ReplayError("UNSUPPORTED_VERSION", "Unsupported MCP fixture plan version")
        name = plan.get("server_name")
        if type(name) is not str or not name:
            raise ReplayError("INVALID_PLAN", "Plan has no server name")
        self.server_name = name
        self._path = branch(name)
        self._tools: dict[str, dict] = {}
        tools = plan.get("tools")
        if type(tools) is not list:
            raise ReplayError("INVALID_PLAN", "Plan has no tool list")
        for tool in tools:
            if (type(tool) is not dict or type(tool.get("name")) is not str
                    or type(tool.get("inputSchema")) is not dict or tool["name"] in self._tools):
                raise ReplayError("INVALID_PLAN", "Invalid plan tool declaration")
            self._tools[tool["name"]] = {key: tool[key] for key in ("name", "description", "inputSchema")
                                         if key in tool}
        entries = plan.get("fixtures")
        if type(entries) is not list:
            raise ReplayError("INVALID_PLAN", "Plan has no fixture list")
        fixtures = []
        for entry in entries:
            if type(entry) is not dict or set(entry) != {"ordinal", "request", "response"}:
                raise ReplayError("INVALID_PLAN", "Invalid plan fixture")
            fixtures.append(Fixture.create(kind="tool", path=self._path, ordinal=entry["ordinal"],
                                           request=entry["request"], response=entry["response"]))
        self._session = FixtureSession(fixtures)
        self.fixtures_manifest_sha256 = self._session.manifest_sha256
        pinned = plan.get("fixtures_manifest_sha256", expected_manifest_sha256)
        for expected in {pinned, expected_manifest_sha256} - {None}:
            if expected != self.fixtures_manifest_sha256:
                self._session.close()
                raise ReplayError("MANIFEST_MISMATCH", "Plan fixtures differ from the pinned manifest")
        ordered = sorted(fixtures, key=lambda fixture: fixture.ordinal)
        self._requests = [fixture.request for fixture in ordered]
        self._recorded_tools = [json.loads(fixture.request)["tool_name"] for fixture in ordered]
        self._recorded_digests = [json.loads(fixture.request)["schema_digest"] for fixture in ordered]
        self._prefix = plan.get("tool_prefix") or f"mcp__{name}__"
        self._recording = plan.get("recording")
        self._next = 0
        self.mismatches: list[dict] = []
        self.status = "running"
        self._session_evidence: dict | None = None

    # JSON-RPC

    def handle(self, message: object) -> dict | None:
        """Answer one decoded JSON-RPC message; ``None`` for notifications and responses."""
        if type(message) is not dict:
            return jsonrpc_error(None, -32600, "Batches and non-object messages are not supported")
        identity = message.get("id")
        method = message.get("method")
        if "id" not in message:
            return None
        if message.get("jsonrpc") != "2.0" or type(method) is not str:
            if method is None and ("result" in message or "error" in message):
                return None
            return jsonrpc_error(identity, -32600, "Invalid JSON-RPC request")
        params = message.get("params", {})
        if params is None:
            params = {}
        if type(params) is not dict:
            return jsonrpc_error(identity, -32602, "Params must be an object")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return jsonrpc_result(identity, {
                "protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": f"anvil-fixtures-{self.server_name}", "version": PLAN_VERSION},
                "instructions": "Recorded tool results served by Anvil replay; nothing is executed.",
            })
        if method == "ping":
            return jsonrpc_result(identity, {})
        if method == "tools/list":
            return jsonrpc_result(identity, {"tools": list(self._tools.values())})
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if type(name) is not str or type(arguments) is not dict:
                return jsonrpc_error(identity, -32602, "tools/call needs a tool name and an arguments object")
            try:
                return jsonrpc_result(identity, self.call_tool(name, arguments, identity, params.get("_meta")))
            except _Mismatch as mismatch:
                record = mismatch.record
                return jsonrpc_error(identity, MISMATCH_ERROR,
                              f"Anvil replay fixture mismatch: {record['kind']} ({record['code']}). "
                              "The recording does not hold this call here; nothing was executed.",
                              {"anvil_replay_mismatch": record})
        return jsonrpc_error(identity, -32601, "Method not supported by an Anvil fixture server")

    def call_tool(self, name: str, arguments: dict, identity: object = None,
                  meta: object = None) -> dict:
        tool_name = self._prefix + name
        position = self._next
        if self.status != "running":
            self._refuse("session_aborted", "SESSION_ABORTED", name, position)
        declared = self._tools.get(name)
        if declared is None:
            self._session.cancel()
            self._refuse("unmatched", "TOOL_UNDECLARED", name, position)
        tool_use = meta.get("claudecode/toolUseId") if type(meta) is dict else None
        request_id = (f"tool_use:{tool_use}" if type(tool_use) is str and tool_use
                      else "jsonrpc:" + json.dumps(identity, sort_keys=True))
        request = {"tool_name": tool_name, "schema_digest": schema_digest(declared["inputSchema"]),
                   "arguments": arguments}
        ordinal = self._claimed_ordinal(request)
        try:
            response = self._session.resolve(request_id=request_id, kind="tool", path=self._path,
                                              ordinal=ordinal, request=request)
        except ReplayError as error:
            self._refuse(self._kind(error.code, request), error.code, name, position)
        self._next += 1
        if response["status"] != "completed":
            # Generation admits only completions; anything else is not servable.
            self._session.cancel()
            self._refuse("unmatched", "RESPONSE_UNSUPPORTED", name, position)
        return served_result(response["result"])

    def _claimed_ordinal(self, request: dict) -> int:
        """Which recorded call this request is: the session then decides whether it may be served.

        An identical recorded request at or after the next position claims the
        first such position, so a call made early is reported as reordered. One
        identical only to calls already served claims the last of them, which
        the session refuses as consumed. Anything else claims the next position.
        """
        try:
            encoded = _request("tool", request)
        except ReplayError:
            return self._next
        identical = [index for index, recorded in enumerate(self._requests) if recorded == encoded]
        later = [index for index in identical if index >= self._next]
        if later:
            return later[0]
        return identical[-1] if identical else self._next

    def _kind(self, code: str, request: dict) -> str:
        if code in _KINDS:
            return _KINDS[code]
        if code == "FIXTURE_MISMATCH" and self._next < len(self._requests):
            if self._recorded_tools[self._next] == request["tool_name"]:
                if self._recorded_digests[self._next] != request["schema_digest"]:
                    return "schema_changed"
                return "changed_arguments"
            return "unmatched"
        if code.startswith("SESSION_"):
            return "session_aborted"
        return "unmatched"

    def _refuse(self, kind: str, code: str, tool: str | None, position: int):
        mismatch = _Mismatch(kind, code, tool[:128] if tool is not None else None, position)
        self.mismatches.append(mismatch.record)
        self.status = "mismatch"
        raise mismatch

    def abort(self, kind: str, code: str) -> None:
        """Fail closed on a transport fault; the session can serve nothing afterwards."""
        self._session.cancel()
        self.mismatches.append({"kind": kind, "code": code, "tool": None, "position": self._next})
        self.status = "mismatch"

    def close(self) -> dict:
        """End the session: every recorded call must have been made. Returns evidence."""
        if self.status == "running":
            try:
                self._session_evidence = self._session.finish()
                self.status = "finished"
            except ReplayError as error:
                self.mismatches.append({"kind": "unconsumed", "code": error.code, "tool": None,
                                        "position": self._next})
                self.status = "unconsumed"
        self._session.close()
        return self.evidence()

    def evidence(self) -> dict:
        """What was served and refused. Holds no recorded request or response."""
        evidence = {"evidence_version": EVIDENCE_VERSION, "server_name": self.server_name,
                    "fixture_policy": "strict", "fixtures_manifest_sha256": self.fixtures_manifest_sha256,
                    "recording": self._recording, "status": self.status, "served": self._next,
                    "recorded": len(self._requests), "mismatches": list(self.mismatches)}
        if self._session_evidence is not None:
            evidence["session"] = self._session_evidence
        return evidence


def jsonrpc_result(identity: object, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": identity, "result": result}


def jsonrpc_error(identity: object, code: int, message: str, data: dict | None = None) -> dict:
    error: dict = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": identity, "error": error}


