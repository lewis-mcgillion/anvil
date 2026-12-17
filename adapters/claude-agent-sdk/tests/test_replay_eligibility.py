"""Which adapter payloads are replay-safe (ANVIL-451).

Unit tests pin the decision in ``anvil_claude_agent_sdk.replay``. Capture
tests drive the real pinned SDK and its bundled Claude Code against a scripted
model on 127.0.0.1 with the same isolation as ``test_capture.py``: a fresh
HOME and CLAUDE_CONFIG_DIR, a dummy key, an emptied process environment and a
refusing proxy, so any non-local attempt fails the test. They skip only when
the pinned SDK or its bundled CLI is missing.
"""

from __future__ import annotations

import json

import pytest

from capture_driver import INPUT_SCHEMA, RECORDED_TEXT, TOOL_NAME, capture
from scripted_model import FINAL_TEXT, RefusingProxy, ScriptedModel
from test_capture import _sdk, isolated_process_env  # noqa: F401 - fixture

RUN_TIMEOUT = 180


@pytest.fixture
def replay():
    _sdk()
    from anvil_claude_agent_sdk import replay

    return replay


# --- the decision -------------------------------------------------------------


def test_only_tools_of_configured_mcp_servers_are_substitutable(replay):
    servers = replay.configured_servers({"inventory": {}, "billing": {}})
    assert servers == {"inventory", "billing"}
    assert replay.mcp_server("mcp__inventory__lookup", servers) == "inventory"
    assert replay.mcp_server("mcp__billing__charge.v2", servers) == "billing"
    for name in ("Bash", "Read", "Agent", "Task", "WebFetch", "ToolSearch", "mcp__other__lookup",
                 "mcp__inventory__", "mcp__inventory__bad name", "mcp_inventory__lookup", "", None, 7):
        assert replay.mcp_server(name, servers) is None, name


def test_a_tool_two_configured_servers_could_own_is_not_substitutable(replay):
    servers = replay.configured_servers({"a": {}, "a__b": {}})
    assert replay.mcp_server("mcp__a__b__lookup", servers) is None
    assert replay.mcp_server("mcp__a__lookup", servers) == "a"


def test_servers_the_adapter_cannot_read_or_name_plainly_are_not_configured(replay):
    assert replay.configured_servers("/path/to/.mcp.json") == frozenset()
    assert replay.configured_servers(None) == frozenset()
    # Claude Code rewrites such names in tool names, and the fixture generator refuses them.
    assert replay.configured_servers({"my server": {}, "x.y": {}, "ok": {}}) == {"ok"}


def test_a_model_call_is_safe_only_when_it_offers_substitutable_tools(replay):
    from anvil_schema.canonical import tool_schema_digest

    servers = frozenset({"inventory"})
    lookup = {"name": TOOL_NAME, "description": "d", "input_schema": INPUT_SCHEMA}
    assert replay.offered_tools({"tools": [lookup]}, servers) == (True, {TOOL_NAME: tool_schema_digest(INPUT_SCHEMA)})
    assert replay.offered_tools({}, servers) == (True, {})
    assert replay.offered_tools({"tools": []}, servers) == (True, {})
    bash = {"name": "Bash", "input_schema": {"type": "object"}}
    web = {"type": "web_search_20250305", "name": "web_search"}
    for unsafe in ({"tools": [lookup, bash]}, {"tools": [lookup, web]}, {"tools": "x"},
                   {"tools": [lookup, {"name": "mcp__other__x", "input_schema": {}}]},
                   {"tools": [{"name": TOOL_NAME, "input_schema": []}]},
                   {"tools": [lookup], "mcp_servers": [{"type": "url", "url": "https://example.invalid"}]}):
        assert replay.offered_tools(unsafe, servers)[0] is False, unsafe
    # The digest of the offered schema is still recorded beside an unsafe tool.
    assert replay.offered_tools({"tools": [lookup, bash]}, servers)[1] == {TOOL_NAME: tool_schema_digest(INPUT_SCHEMA)}


def test_a_schema_without_a_canonical_form_has_no_digest(replay):
    tool = {"name": TOOL_NAME, "input_schema": {"type": "object", "default": 2**60}}
    assert replay.offered_tools({"tools": [tool]}, frozenset({"inventory"})) == (False, {TOOL_NAME: None})


def test_only_content_block_lists_are_servable_results(replay):
    assert replay.servable_result([{"type": "text", "text": "x"}])
    for result in ([], None, "text", {"content": []}, [{"text": "x"}], [{"type": 1}], ["x"]):
        assert not replay.servable_result(result), result


# --- captured runs ------------------------------------------------------------


class Box:
    def __init__(self, root, tool_name: str, tool_input: dict) -> None:
        self.root = root
        self.home, self.config, self.work = root / "home", root / "config", root / "work"
        for path in (self.home, self.config, self.work):
            path.mkdir(parents=True)
        self.model = ScriptedModel(tool_name, tool_input)
        self.proxy = RefusingProxy()

    def __enter__(self):
        self.model.__enter__()
        self.proxy.__enter__()
        return self

    def __exit__(self, *exc):
        self.proxy.__exit__(*exc)
        self.model.__exit__(*exc)

    def env(self) -> dict[str, str]:
        return {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config),
                "TMPDIR": str(self.root), "LANG": "C.UTF-8", "ANTHROPIC_BASE_URL": self.model.url,
                "ANTHROPIC_API_KEY": "scripted-dummy-key", "HTTPS_PROXY": self.proxy.url,
                "HTTP_PROXY": self.proxy.url, "NO_PROXY": "127.0.0.1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
                "ENABLE_TOOL_SEARCH": "false"}

    def capture(self, isolated_process_env, **config) -> dict:
        isolated_process_env(self.env())
        outcome = capture({"env": self.env(), "cwd": str(self.work), "prompt": "Is SKU A in stock?",
                           "model": "claude-sonnet-4-5", "allowed_tools": [TOOL_NAME], "timeout": RUN_TIMEOUT,
                           **config})
        assert not self.proxy.attempts, f"isolation failure: non-local attempts {self.proxy.attempts}"
        return outcome


def _validated(events: list[dict]) -> list[dict]:
    from anvil_schema import validate

    for event in events:
        validate("event", json.dumps(event))
    return events


def _of(events: list[dict], kind: str) -> list[dict]:
    return [event for event in events if event["type"] == kind]


@pytest.mark.parametrize("model_chunks", [False, True])
def test_mcp_only_run_with_builtin_tools_disabled_is_replay_safe(tmp_path, isolated_process_env, model_chunks):
    from anvil_schema.canonical import tool_schema_digest

    _sdk()
    with Box(tmp_path, TOOL_NAME, {"sku": "A"}) as box:
        outcome = box.capture(isolated_process_env, tools=[], model_chunks=model_chunks)
    assert outcome["raised"] is None and outcome["errors"] == []
    assert outcome["calls"] == ["A"] and outcome["result"] == {"subtype": "success", "text": FINAL_TEXT}
    events = _validated(outcome["events"])
    chunks = _of(events, "model.chunk")
    assert bool(chunks) is model_chunks
    # The capture SDK omits every chunk body, so a chunk is never replay-safe.
    assert all(chunk["payload"]["replay_safe"] is False for chunk in chunks)
    unsafe = [(event["type"], event["payload"].get("redactions")) for event in events
              if event["type"] != "model.chunk" and event["payload"]["replay_safe"] is not True]
    assert unsafe == []
    [requested], [completed] = _of(events, "tool.requested"), _of(events, "tool.completed")
    # The digest is the shared definition over the server's declared inputSchema.
    assert requested["payload"]["arguments_schema_digest"] == tool_schema_digest(INPUT_SCHEMA)
    assert requested["payload"]["arguments"] == completed["payload"]["arguments"] == {"sku": "A"}
    assert completed["payload"]["result"] == [{"type": "text", "text": RECORDED_TEXT}]
    assert len(_of(events, "model.requested")) == len(_of(events, "model.completed")) == 2


def test_run_that_calls_a_builtin_tool_is_not_replay_safe(tmp_path, isolated_process_env):
    _sdk()
    with Box(tmp_path, "Read", {"file_path": str(tmp_path / "work" / "note.txt")}) as box:
        (box.work / "note.txt").write_text("hello\n")
        outcome = box.capture(isolated_process_env, tools=["Read"], allowed_tools=["Read", TOOL_NAME],
                              model_chunks=False)
    assert outcome["raised"] is None and outcome["result"]["subtype"] == "success"
    events = _validated(outcome["events"])
    [requested] = _of(events, "tool.requested")
    assert requested["payload"]["tool_name"] == "Read"
    assert "arguments_schema_digest" not in requested["payload"]
    # Built-in tools are on, so nothing but the SDK's own run events is safe.
    assert {event["type"] for event in events if event["payload"]["replay_safe"]} <= {"run.started", "run.completed"}


def test_mcp_only_run_with_builtin_tools_available_is_not_replay_safe(tmp_path, isolated_process_env):
    """Not calling a built-in tool is not enough: a replayed response could."""
    from anvil_schema.canonical import tool_schema_digest

    _sdk()
    with Box(tmp_path, TOOL_NAME, {"sku": "A"}) as box:
        outcome = box.capture(isolated_process_env, tools=None, model_chunks=False)
    assert outcome["calls"] == ["A"]
    events = _validated(outcome["events"])
    assert {event["type"] for event in events if event["payload"]["replay_safe"]} <= {"run.started", "run.completed"}
    # The digest is evidence, recorded for every MCP call of a configured server.
    assert _of(events, "tool.requested")[0]["payload"]["arguments_schema_digest"] == tool_schema_digest(INPUT_SCHEMA)


def test_denied_mcp_call_is_not_replay_safe(tmp_path, isolated_process_env):
    _sdk()
    with Box(tmp_path, TOOL_NAME, {"sku": "A"}) as box:
        outcome = box.capture(isolated_process_env, tools=[], model_chunks=False, deny=["toolu_scripted_1"])
    assert outcome["calls"] == []
    events = _validated(outcome["events"])
    unsafe = {event["type"] for event in events if event["payload"]["replay_safe"] is not True}
    assert unsafe == {"tool.failed"}, unsafe
