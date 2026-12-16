"""Run one Claude Agent SDK query for tests/test_mcp_fixture_replay.py.

Usage: ``python -I fixture_replay_driver.py CONFIG.json``. With
``cli_arguments`` in the config (``replay_cli_arguments``), the SDK's bundled
``claude`` CLI runs in print mode with them instead of the SDK. The config names the
environment, working directory, prompt, allowed tools and the MCP and settings
options (``replay_sdk_options``: the substituted servers, ``setting_sources=[]``
and ``strict_mcp_config``). The process environment is replaced by the
config's before the SDK is imported, because the SDK merges ``os.environ``
into the CLI's environment. Built-in tools are disabled (``tools=[]``), as a
replay of a Claude agent requires (docs/claude-agent-sdk.md).

Exit status 77 means claude-agent-sdk is not installed, is not 0.2.197, has
no bundled CLI for this platform, or bundles a CLI other than 2.1.350; the
calling test skips on it. Prints one JSON object: the
result message's outcome, every tool result the agent received and the names
of the MCP servers Claude Code loaded (its init message).
"""

import asyncio
import json
import os
import subprocess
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

    if "cli_arguments" in config:
        _run_cli(Path(sdk.__file__).parent / "_bundled" / "claude", config)
        return

    # config["options"] is anvil_server.mcp_fixtures.replay_sdk_options(...): the
    # substituted mcp_servers, setting_sources=[] and strict_mcp_config, passed
    # unchanged. Control runs pass less, to show what they exclude.
    options = sdk.ClaudeAgentOptions(
        model=config["model"], cwd=config["cwd"], env=dict(config["env"]),
        allowed_tools=config["allowed_tools"], tools=[], **config["options"],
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
    init = next((message.data for message in messages if isinstance(message, sdk.SystemMessage)
                 and message.subtype == "init"), {})
    print(json.dumps({
        "mcp_servers": sorted(server.get("name", "") for server in init.get("mcp_servers", [])),
        "result": {"type": type(result).__name__, "subtype": getattr(result, "subtype", None),
                   "is_error": getattr(result, "is_error", None), "text": getattr(result, "result", None)},
        "tool_results": tool_results,
    }))


def _run_cli(cli: Path, config: dict) -> None:
    """Run the bundled CLI in print mode with ``config["cli_arguments"]`` (``replay_cli_arguments``)."""
    done = subprocess.run(
        [str(cli), "-p", config["prompt"], "--output-format", "stream-json", "--verbose",
         "--model", config["model"], "--allowedTools", ",".join(config["allowed_tools"]),
         "--tools=", *config["cli_arguments"]],
        cwd=config["cwd"], env=dict(config["env"]), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=config["timeout"])
    if done.returncode != 0:
        print(done.stderr[-3000:], file=sys.stderr)
        raise SystemExit(1)
    messages = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    init = next((m for m in messages if m.get("type") == "system" and m.get("subtype") == "init"), {})
    result = next(m for m in reversed(messages) if m.get("type") == "result")
    tool_results = [
        {"tool_use_id": block["tool_use_id"], "content": block.get("content"),
         "is_error": bool(block.get("is_error"))}
        for m in messages if m.get("type") == "user" and isinstance(m["message"].get("content"), list)
        for block in m["message"]["content"] if block.get("type") == "tool_result"
    ]
    print(json.dumps({
        "mcp_servers": sorted(server.get("name", "") for server in init.get("mcp_servers", [])),
        "result": {"type": "ResultMessage", "subtype": result.get("subtype"),
                   "is_error": result.get("is_error"), "text": result.get("result")},
        "tool_results": tool_results,
    }))


if __name__ == "__main__":
    main(sys.argv[1])
