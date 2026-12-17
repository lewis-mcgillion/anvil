"""Capture one Claude Agent SDK run of the MCP-only sample agent with the adapter.

Used in-process by ``test_replay_eligibility.py`` and as a script by
``tests/test_claude_capture_replay.py`` (``python -I capture_driver.py
CONFIG.json``), which seals, exports and replays what it prints.

The sample agent has one MCP server, ``inventory``, configured in its own
options: an in-process SDK server whose ``lookup`` tool declares the same
``inputSchema`` as ``mcp_stdio_server.TOOL`` and answers ``RECORDED_TEXT``.
The model is whatever ``env["ANTHROPIC_BASE_URL"]`` serves (a scripted model on
127.0.0.1 in every test). Every payload pointer is allowed by the redaction
policy, so only the adapter's own decision and real redactions clear
``replay_safe``.

Config keys: ``env`` (the whole process environment), ``cwd``, ``prompt``,
``model``, ``tools`` (``ClaudeAgentOptions.tools``; ``[]`` disables every
built-in tool), ``allowed_tools``, ``model_chunks``, ``deny`` (tool use ids a
user ``PreToolUse`` hook denies), ``timeout`` and, for the script, ``paths``
(the capture SDK and adapter source directories, put first on ``sys.path``).
Prints one JSON object: the events the exporter sent, the capture errors, the
SKUs the production tool was called with and the result message.

Exit status 77 means claude-agent-sdk is not installed, is not 0.2.197, or
bundles a CLI other than 2.1.350; the calling test skips on it.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

AGENT_SDK_VERSION = "0.2.197"
AGENT_SDK_BUNDLED_CLI_VERSION = "2.1.350"
SERVER = "inventory"
TOOL_NAME = "mcp__inventory__lookup"
INPUT_SCHEMA = {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}
TOOL_DECLARATION = {"name": "lookup", "description": "Look up stock for a SKU.", "inputSchema": INPUT_SCHEMA}
RECORDED_TEXT = json.dumps({"sku": "A", "available": True, "source": "production"})
ALLOW_ALL = ("/content", "/arguments", "/result", "/request", "/response", "/state", "/label",
             "/input", "/output", "/usage")


class RecordingTransport:
    """Acknowledges every batch and keeps the events it was sent."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self._lock = threading.Lock()

    def post(self, path, body, idempotency_key, timeout):
        from anvil import Response

        with self._lock:
            self.bodies.append(body)
        count = len(json.loads(body)["events"])
        return Response(200, {}, json.dumps({"accepted": count, "duplicates": 0}).encode())

    @property
    def events(self) -> list[dict]:
        return [event for body in self.bodies for event in json.loads(body)["events"]]


def capture(config: dict) -> dict:
    """Run the sample agent once under ``ClaudeCapture``. ``os.environ`` must already be ``config["env"]``."""
    import claude_agent_sdk as sdk
    from anvil import AsyncAnvilClient, RedactionPolicy
    from anvil._types import uuid7

    from anvil_claude_agent_sdk import ADAPTER_VERSION, Ineligible
    from anvil_claude_agent_sdk.capture import ClaudeCapture

    calls: list[str] = []
    outcome: dict = {"calls": calls, "errors": [], "raised": None}

    @sdk.tool("lookup", TOOL_DECLARATION["description"], INPUT_SCHEMA)
    async def lookup(args):
        calls.append(args["sku"])
        return {"content": [{"type": "text", "text": RECORDED_TEXT}]}

    async def deny(data, tool_use_id, context):
        if data["tool_use_id"] in config.get("deny", ()):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "denied by the user hook"}}
        return {}

    options = sdk.ClaudeAgentOptions(
        cwd=config["cwd"], model=config["model"], env=dict(config["env"]), setting_sources=[],
        mcp_servers={SERVER: sdk.create_sdk_mcp_server(SERVER, tools=[lookup])},
        tools=config["tools"], allowed_tools=config["allowed_tools"],
        hooks={"PreToolUse": [sdk.HookMatcher(hooks=[deny])]},
    )

    async def main() -> None:
        transport = RecordingTransport()
        client = AsyncAnvilClient(transport=transport, redaction=RedactionPolicy(allow=ALLOW_ALL))
        async with client:
            try:
                async with client.run("inventory-agent", run_id=uuid7(), stream_id=uuid7(),
                                      adapter="claude-agent-sdk", adapter_version=ADAPTER_VERSION) as run:
                    recorder = ClaudeCapture(run, model_chunks=config["model_chunks"])
                    async with asyncio.timeout(config["timeout"]):
                        async for message in recorder.query(prompt=config["prompt"], options=options):
                            if isinstance(message, sdk.ResultMessage):
                                outcome["result"] = {"subtype": message.subtype, "text": message.result}
            except Ineligible as error:
                outcome["raised"] = str(error)
            outcome["errors"] = recorder.errors
            await client.flush(10)
        outcome["events"] = transport.events

    asyncio.run(main())
    return outcome


def _unsupported(reason: str):
    print(reason, file=sys.stderr)
    raise SystemExit(77)


def main(config_path: str) -> None:
    config = json.loads(Path(config_path).read_text())
    os.environ.clear()
    os.environ.update(config["env"])
    sys.path[:0] = config["paths"]
    try:
        installed = version("claude-agent-sdk")
    except PackageNotFoundError:
        _unsupported("claude-agent-sdk is not installed")
    if installed != AGENT_SDK_VERSION:
        _unsupported(f"unsupported claude-agent-sdk {installed}; verified {AGENT_SDK_VERSION}")
    from claude_agent_sdk._cli_version import __cli_version__

    if __cli_version__ != AGENT_SDK_BUNDLED_CLI_VERSION:
        _unsupported(f"bundled Claude Code {__cli_version__}; verified {AGENT_SDK_BUNDLED_CLI_VERSION}")
    print(json.dumps(capture(config)))


if __name__ == "__main__":
    main(sys.argv[1])
