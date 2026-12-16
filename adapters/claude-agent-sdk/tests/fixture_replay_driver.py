"""Run one Claude Agent SDK query for tests/test_mcp_fixture_replay.py.

Usage: ``python -I fixture_replay_driver.py CONFIG.json``. The config names the
environment, working directory, prompt, MCP servers and allowed tools. The
process environment is replaced by the config's before the SDK is imported,
because the SDK merges ``os.environ`` into the CLI's environment. Built-in
tools are disabled (``tools=[]``) and no settings source is loaded, as a
replay of a Claude agent requires (docs/claude-agent-sdk.md).

Exit status 77 means the pinned SDK or its bundled CLI is not installed; the
calling test skips on it and on nothing else. Prints one JSON object: the
result message's outcome and every tool result the agent received.
"""

import asyncio
import json
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

AGENT_SDK_VERSION = "0.2.197"
AGENT_SDK_BUNDLED_CLI_VERSION = "2.1.350"


def _unsupported(reason: str):
    print(reason, file=sys.stderr)
    raise SystemExit(77)


def main(config_path: str) -> None:
    config = json.loads(Path(config_path).read_text())
    os.environ.clear()
    os.environ.update(config["env"])
    try:
        installed = version("claude-agent-sdk")
    except PackageNotFoundError:
        _unsupported("claude-agent-sdk is not installed")
    if installed != AGENT_SDK_VERSION:
        _unsupported(f"unsupported claude-agent-sdk {installed}; verified {AGENT_SDK_VERSION}")
    import claude_agent_sdk as sdk
    from claude_agent_sdk._cli_version import __cli_version__

    if not (Path(sdk.__file__).parent / "_bundled" / "claude").is_file():
        _unsupported("claude-agent-sdk wheel has no bundled claude CLI for this platform")
    if __cli_version__ != AGENT_SDK_BUNDLED_CLI_VERSION:
        _unsupported(f"bundled Claude Code {__cli_version__}; verified {AGENT_SDK_BUNDLED_CLI_VERSION}")

    options = sdk.ClaudeAgentOptions(
        model=config["model"], cwd=config["cwd"], env=dict(config["env"]),
        mcp_servers=config["mcp_servers"], allowed_tools=config["allowed_tools"],
        setting_sources=[], tools=[],
    )

    async def run() -> list:
        async with asyncio.timeout(config["timeout"]):
            return [message async for message in sdk.query(prompt=config["prompt"], options=options)]

    messages = asyncio.run(run())
    result = messages[-1]
    tool_results = [
        {"tool_use_id": block.tool_use_id, "content": block.content, "is_error": bool(block.is_error)}
        for message in messages if isinstance(message, sdk.UserMessage) and isinstance(message.content, list)
        for block in message.content if isinstance(block, sdk.ToolResultBlock)
    ]
    print(json.dumps({
        "result": {"type": type(result).__name__, "subtype": getattr(result, "subtype", None),
                   "is_error": getattr(result, "is_error", None), "text": getattr(result, "result", None)},
        "tool_results": tool_results,
    }))


if __name__ == "__main__":
    main(sys.argv[1])
