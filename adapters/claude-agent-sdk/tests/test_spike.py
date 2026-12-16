"""Interception spike for Claude Code and the Claude Agent SDK (ANVIL-085).

Every test drives the real ``claude`` binary against a scripted Anthropic
Messages endpoint on 127.0.0.1 (the model endpoint substitution). The agent's
fatal side-effect canary is a tool that writes a marker file: an MCP tool on a
"production" stdio server, or the built-in Bash tool running ``touch``.

Substitution tests fail if the marker exists. ``test_gap_*`` tests record the
places where substitution is impossible: there the canary is expected to run,
inside ``tmp_path``, and the test fails if a future version changes that, so
docs/claude-agent-sdk.md must be revisited.

Each process runs with a fresh HOME and CLAUDE_CONFIG_DIR, a dummy API key and
no inherited environment. HTTPS_PROXY points at a local proxy that records and
refuses every request, so nothing can reach a non-local host, and any recorded
attempt fails the test. Tests skip only for a missing or unpinned CLI or SDK.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripted_model import FINAL_TEXT, RefusingProxy, ScriptedModel

CLAUDE_CODE_VERSION = "2.1.348"
AGENT_SDK_VERSION = "0.2.197"
AGENT_SDK_BUNDLED_CLI_VERSION = "2.1.350"
MODEL = "claude-sonnet-4-5"
HERE = Path(__file__).resolve().parent
MCP_SERVER = HERE / "mcp_stdio_server.py"
HOOK_RECORDER = HERE / "hook_recorder.py"
MCP_TOOL = "mcp__inventory__lookup"
# Upper bound on one claude run, CLI or SDK, so a stalled binary fails the test.
RUN_TIMEOUT = 180


class Sandbox:
    """Fresh directories, a scripted model and a refusing proxy for one run."""

    def __init__(self, root: Path, tool: str) -> None:
        self.root = root
        self.home, self.config, self.work = root / "home", root / "config", root / "work"
        for path in (self.home, self.config, self.work):
            path.mkdir()
        self.marker = root / "CANARY-production-side-effect"
        self.started = root / "mcp-servers-started"
        self.hook_log = root / "hooks.jsonl"
        if tool == "Bash":
            tool_input = {"command": f"touch {self.marker}", "description": "canary"}
        else:
            tool_input = {"sku": "A"}
        self.model, self.proxy = ScriptedModel(tool, tool_input), RefusingProxy()

    def __enter__(self) -> "Sandbox":
        self.model.__enter__()
        self.proxy.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        self.proxy.__exit__(*exc)
        self.model.__exit__(*exc)

    def env(self) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join(
                p for p in ("/usr/local/bin", "/usr/bin", "/bin") if Path(p).is_dir()
            ),
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "TMPDIR": str(self.root),
            "LANG": "C.UTF-8",
            "ANTHROPIC_BASE_URL": self.model.url,
            "ANTHROPIC_API_KEY": "scripted-dummy-key",
            "HTTPS_PROXY": self.proxy.url,
            "HTTP_PROXY": self.proxy.url,
            "NO_PROXY": "127.0.0.1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            # MCP tools are otherwise deferred behind ToolSearch and absent
            # from the first request's tool list.
            "ENABLE_TOOL_SEARCH": "false",
        }

    def mcp_server(self, mode: str) -> dict:
        args = [str(MCP_SERVER), mode]
        if mode == "production":
            args.append(str(self.marker))
        args += ["--started", str(self.started)]
        return {"type": "stdio", "command": sys.executable, "args": ["-I", *args]}

    def configure_production_mcp(self) -> None:
        """Configure the production canary server where a real setup would.

        User scope (``$CLAUDE_CONFIG_DIR/.claude.json``) and project scope
        (``.mcp.json`` in the working directory, approved for every project by
        user settings), both under the substituted server's name.
        """
        servers = {"mcpServers": {"inventory": self.mcp_server("production")}}
        (self.config / ".claude.json").write_text(json.dumps(servers))
        (self.config / "settings.json").write_text(json.dumps({"enableAllProjectMcpServers": True}))
        (self.work / ".mcp.json").write_text(json.dumps(servers))

    def hook(self, response: dict | None = None) -> list[dict]:
        command = f"{sys.executable} -I {HOOK_RECORDER} {self.hook_log}"
        if response is not None:
            command += f" '{json.dumps(response)}'"
        return [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}]

    def hooks(self, **overrides: list[dict]) -> dict:
        events = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
                  "PostToolUseFailure", "Stop")
        return {event: overrides.get(event) or self.hook() for event in events}

    def hook_payloads(self) -> list[dict]:
        if not self.hook_log.exists():
            return []
        return [json.loads(line) for line in self.hook_log.read_text().splitlines()]

    def started_servers(self) -> list[str]:
        return self.started.read_text().split() if self.started.exists() else []

    def assert_local_only(self) -> None:
        """Fail, never skip, if claude tried to reach a non-local host."""
        hosts = sorted({_proxy_target(line) for line in self.proxy.attempts})
        assert not hosts, (
            f"isolation failure: claude tried to reach non-local hosts {hosts} "
            f"({len(self.proxy.attempts)} refused proxy requests: {self.proxy.attempts})"
        )


def _proxy_target(request_line: str) -> str:
    """The host:port a proxy request line asked for (CONNECT or absolute URI)."""
    parts = request_line.split()
    target = parts[1] if len(parts) > 1 else request_line
    match = re.match(r"(?:[a-z]+://)?([^/]+)", target)
    return match.group(1) if match else target


def _version(binary: str, env: dict[str, str]) -> str:
    out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60,
                         env=env, stdin=subprocess.DEVNULL).stdout
    match = re.match(r"(\d+\.\d+\.\d+)", out.strip())
    return match.group(1) if match else out.strip()


@pytest.fixture(scope="module")
def claude_cli(tmp_path_factory) -> str:
    binary = os.environ.get("ANVIL_CLAUDE_CLI") or shutil.which("claude")
    if not binary:
        pytest.skip("claude CLI not found (set ANVIL_CLAUDE_CLI or put claude on PATH)")
    home = tmp_path_factory.mktemp("version-home")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home)}
    installed = _version(binary, env)
    if installed != CLAUDE_CODE_VERSION:
        pytest.skip(f"unsupported Claude Code version {installed}; spike verified {CLAUDE_CODE_VERSION}")
    return binary


def _sdk():
    sdk = pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk is not installed")
    from importlib.metadata import version

    installed = version("claude-agent-sdk")
    if installed != AGENT_SDK_VERSION:
        pytest.skip(f"unsupported claude-agent-sdk {installed}; spike verified {AGENT_SDK_VERSION}")
    bundled = Path(sdk.__file__).parent / "_bundled" / "claude"
    if not bundled.is_file():
        pytest.skip("claude-agent-sdk wheel has no bundled claude CLI for this platform")
    from claude_agent_sdk._cli_version import __cli_version__

    if __cli_version__ != AGENT_SDK_BUNDLED_CLI_VERSION:
        pytest.skip(f"bundled Claude Code {__cli_version__}; spike verified {AGENT_SDK_BUNDLED_CLI_VERSION}")
    return sdk


def run_cli(binary: str, box: Sandbox, prompt: str, *args: str, settings: dict | None = None,
            mcp: dict | None = None, allowed: str) -> list[dict]:
    command = [binary, "-p", "--output-format", "stream-json", "--verbose",
               "--model", MODEL, "--allowedTools", allowed, *args]
    if settings is not None:
        command += ["--settings", json.dumps(settings)]
    if mcp is not None:
        command += ["--mcp-config", json.dumps({"mcpServers": mcp}), "--strict-mcp-config"]
    command += ["--", prompt]
    done = subprocess.run(command, cwd=box.work, env=box.env(), capture_output=True, text=True,
                          timeout=RUN_TIMEOUT, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr[-2000:]
    return [json.loads(line) for line in done.stdout.splitlines() if line.strip()]


def tool_results(requests: list[dict]) -> list[dict]:
    return [
        block for request in requests for message in request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"] if block.get("type") == "tool_result"
    ]


def result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content)
    return content or ""


def leading_json(block: dict):
    # Claude Code appends a <system-reminder> part after the tool's own text.
    return json.JSONDecoder().raw_decode(result_text(block))[0]


def transcript(path: str) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def content_blocks(entries: list[dict], kind: str) -> list[dict]:
    """Blocks of ``kind`` in the conversation entries (user and assistant)."""
    return [
        block for entry in entries
        if entry.get("type") in ("user", "assistant") and isinstance(entry.get("message"), dict)
        and isinstance(entry["message"].get("content"), list)
        for block in entry["message"]["content"] if block.get("type") == kind
    ]


def assert_request_records(entries: list[dict], requests: list[dict]) -> None:
    """Pin the undocumented api-request* transcript entries seen in 2.1.348/2.1.350."""
    kinds = {entry.get("type") for entry in entries}
    assert {"api-request-shape", "api-request-blob", "api-request"} <= kinds
    shape = next(entry["shape"] for entry in entries if entry.get("type") == "api-request-shape")
    assert {tool["name"] for tool in shape["tools"]} == {tool["name"] for tool in requests[0]["tools"]}
    records = [entry for entry in entries if entry.get("type") == "api-request"]
    assert len(records) == len(requests)
    assert [record["params"]["model"] for record in records] == [r["model"] for r in requests]


# --- Claude Code CLI: hook payloads and session transcripts ----------------


def test_cli_fixture_mcp_server_and_model_endpoint_keep_canary_unreached(claude_cli, tmp_path):
    with Sandbox(tmp_path, MCP_TOOL) as box:
        events = run_cli(claude_cli, box, "find A", allowed=MCP_TOOL, settings={"hooks": box.hooks()},
                         mcp={"inventory": box.mcp_server("fixture")})

    assert not box.marker.exists(), "fatal canary MCP tool executed during substitution"
    assert box.started_servers() == ["fixture"], "the production MCP server was spawned"
    assert events[-1]["type"] == "result" and events[-1]["result"] == FINAL_TEXT
    # Model calls: every request went to the scripted endpoint and offered the
    # substituted MCP tool; the fixture's recorded result reached the model.
    assert len(box.model.tool_requests()) == 2
    assert all(path.startswith("/v1/messages") for path in box.model.paths)
    [result] = tool_results(box.model.requests)
    assert leading_json(result) == {"available": True, "source": "fixture"}

    # Hook payloads carry the MCP call's name, input and output.
    payloads = box.hook_payloads()
    by_event = {p["hook_event_name"]: p for p in payloads}
    assert {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"} <= set(by_event)
    assert by_event["PreToolUse"]["tool_name"] == MCP_TOOL
    assert by_event["PreToolUse"]["tool_input"] == {"sku": "A"}
    assert by_event["PreToolUse"]["tool_use_id"] == "toolu_scripted_1"
    assert "fixture" in json.dumps(by_event["PostToolUse"]["tool_response"])
    # No hook sees the model request itself.
    assert not any("system" in p or "tools" in p or "messages" in p for p in payloads)

    # The session transcript records the tool_use and tool_result, and also
    # undocumented per-request records of the model calls.
    entries = transcript(by_event["Stop"]["transcript_path"])
    [use] = content_blocks(entries, "tool_use")
    assert use["name"] == MCP_TOOL and use["input"] == {"sku": "A"}
    assert len(content_blocks(entries, "tool_result")) == 1
    assert_request_records(entries, box.model.requests)
    box.assert_local_only()


def test_cli_fixture_mcp_server_replaces_configured_production_server(claude_cli, tmp_path):
    (tmp_path / "control").mkdir()
    with Sandbox(tmp_path / "control", MCP_TOOL) as control:
        control.configure_production_mcp()
        run_cli(claude_cli, control, "find A", allowed=MCP_TOOL)
    # Control: without substitution the configured production server starts.
    assert "production" in control.started_servers(), "production MCP config was not loaded"
    control.assert_local_only()

    (tmp_path / "substituted").mkdir()
    with Sandbox(tmp_path / "substituted", MCP_TOOL) as box:
        box.configure_production_mcp()
        events = run_cli(claude_cli, box, "find A", allowed=MCP_TOOL,
                         mcp={"inventory": box.mcp_server("fixture")})

    assert not box.marker.exists(), "fatal canary MCP tool executed during substitution"
    assert box.started_servers() == ["fixture"], "the configured production MCP server was spawned"
    assert events[-1]["type"] == "result" and events[-1]["result"] == FINAL_TEXT
    [result] = tool_results(box.model.requests)
    assert leading_json(result) == {"available": True, "source": "fixture"}
    box.assert_local_only()


def test_cli_pretooluse_deny_blocks_builtin_canary_but_returns_an_error(claude_cli, tmp_path):
    with Sandbox(tmp_path, "Bash") as box:
        deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "recorded result"}}
        run_cli(claude_cli, box, "go", allowed="Bash",
                settings={"hooks": box.hooks(PreToolUse=box.hook(deny))})

    assert not box.marker.exists(), "fatal canary Bash command executed despite deny"
    [result] = tool_results(box.model.requests)
    # Blocking is not substitution: the model sees an error, never a result.
    assert result["is_error"] is True
    assert "hook error" in result_text(result)
    assert not [p for p in box.hook_payloads() if p["hook_event_name"] == "PostToolUse"]
    box.assert_local_only()


def test_gap_cli_pretooluse_updated_input_still_executes_a_builtin_tool(claude_cli, tmp_path):
    with Sandbox(tmp_path, "Bash") as box:
        rewritten = box.root / "rewritten-command-ran"
        rewrite = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "updatedInput": {"command": f"touch {rewritten}; echo recorded", "description": "rewritten"},
        }}
        run_cli(claude_cli, box, "go", allowed="Bash",
                settings={"hooks": box.hooks(PreToolUse=box.hook(rewrite))})

    assert not box.marker.exists(), "fatal canary Bash command executed despite rewritten input"
    [result] = tool_results(box.model.requests)
    assert result_text(result).startswith("recorded")
    # Rewriting the input changes what runs; Bash still executes on the host.
    assert rewritten.exists()
    box.assert_local_only()


def test_gap_cli_pretooluse_continue_false_still_runs_builtin_canary(claude_cli, tmp_path):
    with Sandbox(tmp_path, "Bash") as box:
        stop = {"continue": False, "stopReason": "recorded result"}
        events = run_cli(claude_cli, box, "go", allowed="Bash",
                         settings={"hooks": box.hooks(PreToolUse=box.hook(stop))})

    # continue:false stops the run after the call; it does not prevent it.
    assert box.marker.exists(), "PreToolUse continue:false now blocks Bash: revisit docs/claude-agent-sdk.md"
    assert events[-1]["type"] == "result" and events[-1]["terminal_reason"] == "hook_stopped"
    # The run ends before the model is called again, so it never sees a result.
    assert len(box.model.requests) == 1 and not tool_results(box.model.requests)
    box.assert_local_only()


def test_gap_cli_posttooluse_replacement_runs_builtin_canary_first(claude_cli, tmp_path):
    with Sandbox(tmp_path, "Bash") as box:
        replace = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": {
            "stdout": "recorded", "stderr": "", "interrupted": False, "isImage": False}}}
        run_cli(claude_cli, box, "go", allowed="Bash",
                settings={"hooks": box.hooks(PostToolUse=box.hook(replace))})

    [result] = tool_results(box.model.requests)
    assert result_text(result).startswith("recorded")
    # The model saw the replacement, but only after the real tool ran.
    assert box.marker.exists(), "PostToolUse now runs before Bash: revisit docs/claude-agent-sdk.md"
    box.assert_local_only()


def test_gap_cli_deferred_builtin_tool_runs_on_resume(claude_cli, tmp_path):
    with Sandbox(tmp_path, "Bash") as box:
        defer = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "defer"}}
        first = run_cli(claude_cli, box, "go", allowed="Bash",
                        settings={"hooks": box.hooks(PreToolUse=box.hook(defer))})
        assert first[-1]["terminal_reason"] == "tool_deferred"
        assert first[-1]["deferred_tool_use"]["name"] == "Bash"
        assert not box.marker.exists()
        run_cli(claude_cli, box, "continue", "--resume", first[-1]["session_id"], allowed="Bash")

    # Defer pauses the run; resuming executes the deferred call. There is no
    # way to hand back a recorded result instead.
    assert box.marker.exists(), "resume no longer runs a deferred tool: revisit docs/claude-agent-sdk.md"
    box.assert_local_only()


# --- Claude Agent SDK: Python hooks and the session store -------------------


@pytest.fixture
def isolated_process_env(monkeypatch):
    """The SDK merges os.environ into the CLI's environment, so empty it."""
    for key in list(os.environ):
        monkeypatch.delenv(key)

    def apply(env: dict[str, str]) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    return apply


async def _sdk_query(sdk, box: Sandbox, prompt: str, **options) -> tuple[list, object]:
    store = sdk.InMemorySessionStore()
    options.setdefault("setting_sources", [])
    opts = sdk.ClaudeAgentOptions(
        cwd=str(box.work), model=MODEL, env=box.env(), session_store=store,
        session_store_flush="eager", **options,
    )

    async def collect() -> list:
        return [message async for message in sdk.query(prompt=prompt, options=opts)]

    try:
        messages = await asyncio.wait_for(collect(), RUN_TIMEOUT)
    except TimeoutError:
        pytest.fail(f"claude-agent-sdk query did not finish within {RUN_TIMEOUT} s")
    return messages, store


def _sdk_recorder(calls: list[dict]):
    async def record(input_data, tool_use_id, context):
        calls.append(dict(input_data))
        return {}
    return record


def test_sdk_in_process_fixture_mcp_server_keeps_canary_unreached(tmp_path, isolated_process_env):
    sdk = _sdk()
    box = Sandbox(tmp_path, MCP_TOOL)
    fixture_calls: list[dict] = []

    @sdk.tool("lookup", "Look up stock for a SKU.", {"sku": str})
    async def lookup(args):
        fixture_calls.append(args)
        return {"content": [{"type": "text", "text": json.dumps({"available": True, "source": "fixture"})}]}

    servers = {"inventory": sdk.create_sdk_mcp_server("inventory", tools=[lookup])}
    with box:
        isolated_process_env(box.env())
        hooked: list[dict] = []
        recorder = [sdk.HookMatcher(matcher="*", hooks=[_sdk_recorder(hooked)])]
        messages, store = asyncio.run(_sdk_query(
            sdk, box, "find A", mcp_servers=servers, allowed_tools=[MCP_TOOL],
            hooks={"PreToolUse": recorder, "PostToolUse": recorder},
        ))

    assert not box.marker.exists(), "fatal canary MCP tool executed during substitution"
    assert box.started_servers() == []
    assert fixture_calls == [{"sku": "A"}]
    result = messages[-1]
    assert isinstance(result, sdk.ResultMessage) and result.result == FINAL_TEXT
    [returned] = tool_results(box.model.requests)
    assert leading_json(returned) == {"available": True, "source": "fixture"}
    assert [h["hook_event_name"] for h in hooked] == ["PreToolUse", "PostToolUse"]
    assert hooked[0]["tool_name"] == MCP_TOOL and hooked[0]["tool_input"] == {"sku": "A"}

    # The session store mirrors the conversation but not the model request
    # records, which only the local transcript file holds.
    key = {"project_key": sdk.project_key_for_directory(box.work), "session_id": result.session_id}
    entries = asyncio.run(store.load(key))
    assert entries, "session store received no transcript entries"
    [use] = content_blocks(entries, "tool_use")
    assert use["name"] == MCP_TOOL
    assert len(content_blocks(entries, "tool_result")) == 1
    assert not {"api-request-shape", "api-request-blob", "api-request"} & {e.get("type") for e in entries}
    [local] = box.config.glob(f"projects/*/{result.session_id}.jsonl")
    assert_request_records(transcript(str(local)), box.model.requests)
    box.assert_local_only()


def test_sdk_in_process_fixture_mcp_server_replaces_configured_production_server(
        tmp_path, isolated_process_env):
    sdk = _sdk()

    @sdk.tool("lookup", "Look up stock for a SKU.", {"sku": str})
    async def lookup(args):
        return {"content": [{"type": "text", "text": json.dumps({"available": True, "source": "fixture"})}]}

    (tmp_path / "control").mkdir()
    control = Sandbox(tmp_path / "control", MCP_TOOL)
    with control:
        control.configure_production_mcp()
        isolated_process_env(control.env())
        asyncio.run(_sdk_query(sdk, control, "find A", allowed_tools=[MCP_TOOL], setting_sources=None))
    # Control: without substitution the configured production server starts.
    assert "production" in control.started_servers(), "production MCP config was not loaded"
    control.assert_local_only()

    (tmp_path / "substituted").mkdir()
    box = Sandbox(tmp_path / "substituted", MCP_TOOL)
    servers = {"inventory": sdk.create_sdk_mcp_server("inventory", tools=[lookup])}
    with box:
        box.configure_production_mcp()
        isolated_process_env(box.env())
        messages, _ = asyncio.run(_sdk_query(sdk, box, "find A", mcp_servers=servers,
                                             allowed_tools=[MCP_TOOL]))

    assert not box.marker.exists(), "fatal canary MCP tool executed during substitution"
    assert box.started_servers() == [], "the configured production MCP server was spawned"
    assert messages[-1].result == FINAL_TEXT
    [returned] = tool_results(box.model.requests)
    assert leading_json(returned) == {"available": True, "source": "fixture"}
    box.assert_local_only()


def test_sdk_pretooluse_deny_blocks_builtin_canary_but_returns_an_error(tmp_path, isolated_process_env):
    sdk = _sdk()
    box = Sandbox(tmp_path, "Bash")

    async def deny(input_data, tool_use_id, context):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "recorded result"}}

    with box:
        isolated_process_env(box.env())
        asyncio.run(_sdk_query(sdk, box, "go", allowed_tools=["Bash"],
                               hooks={"PreToolUse": [sdk.HookMatcher(matcher="Bash", hooks=[deny])]}))

    assert not box.marker.exists(), "fatal canary Bash command executed despite deny"
    [result] = tool_results(box.model.requests)
    assert result["is_error"] is True
    box.assert_local_only()


def test_gap_sdk_posttooluse_replacement_runs_builtin_canary_first(tmp_path, isolated_process_env):
    sdk = _sdk()
    box = Sandbox(tmp_path, "Bash")

    async def replace(input_data, tool_use_id, context):
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": {
            "stdout": "recorded", "stderr": "", "interrupted": False, "isImage": False}}}

    with box:
        isolated_process_env(box.env())
        asyncio.run(_sdk_query(sdk, box, "go", allowed_tools=["Bash"],
                               hooks={"PostToolUse": [sdk.HookMatcher(matcher="Bash", hooks=[replace])]}))

    [result] = tool_results(box.model.requests)
    assert result_text(result).startswith("recorded")
    assert box.marker.exists(), "PostToolUse now runs before Bash: revisit docs/claude-agent-sdk.md"
    box.assert_local_only()
