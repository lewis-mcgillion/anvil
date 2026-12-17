"""Conformance tests for the Claude Agent SDK capture adapter (ANVIL-086).

Every test drives the real pinned ``claude-agent-sdk`` and its bundled Claude
Code against the scripted sample agent in ``sample_agent.py``, on 127.0.0.1,
with a fresh HOME and CLAUDE_CONFIG_DIR, a dummy key and an emptied process
environment. A refusing proxy records any non-local attempt, which fails the
test. Tests skip only when the pinned SDK or its bundled CLI is missing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import threading

import pytest

from sample_agent import FINAL, TOOL, AgentModel, Sandbox, options
from scripted_model import _stream_events

RUN_TIMEOUT = 180
CANARY = "anvil-canary-7f3e9b21-do-not-export"
ALLOW_ALL = ("/content", "/arguments", "/result", "/request", "/response", "/state", "/label", "/input")


def _sdk():
    sdk = pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk is not installed")
    from importlib.metadata import version

    from test_spike import AGENT_SDK_BUNDLED_CLI_VERSION, AGENT_SDK_VERSION

    if version("claude-agent-sdk") != AGENT_SDK_VERSION:
        pytest.skip(f"unsupported claude-agent-sdk {version('claude-agent-sdk')}")
    from claude_agent_sdk._cli_version import __cli_version__

    if __cli_version__ != AGENT_SDK_BUNDLED_CLI_VERSION:
        pytest.skip(f"bundled Claude Code {__cli_version__} is not the verified version")
    return sdk


@pytest.fixture
def isolated_process_env(monkeypatch):
    """The SDK merges os.environ into the CLI's environment, so empty it."""
    for key in list(os.environ):
        monkeypatch.delenv(key)

    def apply(env: dict[str, str]) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    return apply


class RecordingTransport:
    """Acknowledges every batch and keeps the exact bytes it was sent."""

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


class Inventory:
    """The sample tool. A and B wait for each other, so they must overlap."""

    def __init__(self, secret: str | None = None, block: str | None = None) -> None:
        self.calls: list[str] = []
        self.secret, self.block = secret, block
        self.started = {"A": asyncio.Event(), "B": asyncio.Event()}
        self.blocked = asyncio.Event()
        self.overlapped = False

    async def __call__(self, sku: str) -> dict:
        self.calls.append(sku)
        if sku == self.block:
            self.blocked.set()
            await asyncio.Event().wait()
        if sku in self.started:
            self.started[sku].set()
            await asyncio.wait_for(self.started["B" if sku == "A" else "A"].wait(), 30)
            self.overlapped = True
        if sku == "FAIL":
            raise RuntimeError("inventory backend failed")
        result = {"sku": sku, "available": True}
        if self.secret:
            result["note"] = f"internal reference {self.secret}"
        return {"content": [{"type": "text", "text": json.dumps(result)}]}


class Recorder:
    """A user hook that must keep firing when capture hooks are merged in.
    It denies the calls in ``deny``."""

    def __init__(self, deny: tuple[str, ...] = ()) -> None:
        self.tool_use_ids: list[str] = []
        self.deny = deny

    async def __call__(self, data, tool_use_id, context):
        self.tool_use_ids.append(data["tool_use_id"])
        if data["tool_use_id"] in self.deny:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "denied by the user hook"}}
        return {}


async def _collect(stream, into: list) -> None:
    async for message in stream:
        into.append(message)


def run_agent(sdk, box: Sandbox, *, capture_policy=None, secret=None, block=None,
              cancel_when=None, deny=()):
    """Run the sample agent, plain (``capture_policy is None``) or captured.

    Returns a dict with the SDK messages, any exception the run raised, the
    inventory, the user hook record and, when captured, the capture object and
    the buffered and sent events.
    """
    from anvil import AsyncAnvilClient
    from anvil._types import uuid7

    from anvil_claude_agent_sdk import ADAPTER_VERSION
    from anvil_claude_agent_sdk.capture import ClaudeCapture

    outcome: dict = {"messages": []}

    async def main() -> None:
        inventory, recorder = Inventory(secret, block), Recorder(deny)
        outcome.update(inventory=inventory, recorder=recorder)
        opts = options(sdk, box, inventory, hooks={"PreToolUse": [sdk.HookMatcher(hooks=[recorder])]})
        if capture_policy is None:
            try:
                await asyncio.wait_for(_collect(sdk.query(prompt="go", options=opts), outcome["messages"]),
                                       RUN_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - compared with the captured run
                outcome["error"] = [type(exc).__name__, str(exc)]
            return
        transport = RecordingTransport()
        client = AsyncAnvilClient(transport=transport, redaction=capture_policy)
        buffered: list[bytes] = []
        submit = client._exporter.submit

        def record_submit(event, sequence):
            buffered.append(json.dumps(event).encode())
            return submit(event, sequence)

        client._exporter.submit = record_submit
        outcome.update(transport=transport, buffered=buffered)
        async with client:
            try:
                async with client.run("sample", run_id=uuid7(), stream_id=uuid7(), adapter="claude-agent-sdk",
                                      adapter_version=ADAPTER_VERSION) as run:
                    capture = outcome["capture"] = ClaudeCapture(run)
                    task = asyncio.ensure_future(
                        _collect(capture.query(prompt="go", options=opts), outcome["messages"]))
                    if cancel_when is not None:
                        await asyncio.wait_for(cancel_when(outcome), 120)
                        task.cancel()
                    try:
                        await asyncio.wait_for(task, RUN_TIMEOUT)
                    except asyncio.CancelledError:
                        outcome["cancelled"] = True
                        if not task.cancelled():
                            raise
            except Exception as exc:  # noqa: BLE001 - compared with the plain run
                outcome["error"] = [type(exc).__name__, str(exc)]
            await client.flush(10)

    asyncio.run(main())
    box.assert_local_only()
    return outcome


def trace(sdk, messages: list) -> dict:
    """What the sample agent did, without session-specific identifiers."""
    def block(item):
        if isinstance(item, sdk.TextBlock):
            return ["text", item.text]
        if isinstance(item, sdk.ToolUseBlock):
            return ["tool_use", item.id, item.name, item.input]
        if isinstance(item, sdk.ToolResultBlock):
            text = json.dumps(item.content)
            return ["tool_result", item.tool_use_id, bool(item.is_error),
                    re.sub(r"agentId: [0-9a-f]+", "agentId: *", text) if "Subagent" not in text else "handback"]
        return [type(item).__name__]

    turns = sorted(json.dumps([type(m).__name__, m.parent_tool_use_id, [block(b) for b in m.content]])
                   for m in messages if isinstance(m, (sdk.AssistantMessage, sdk.UserMessage))
                   and isinstance(m.content, list))
    results = [m for m in messages if isinstance(m, sdk.ResultMessage)]
    return {"turns": turns, "result": [[r.subtype, r.is_error, r.result, r.num_turns] for r in results]}


def model_trace(model: AgentModel) -> list:
    """The conversation shape every model request carried."""
    # Parallel results arrive in completion order, so blocks are compared as sets.
    return sorted(json.dumps([[m["role"], sorted([b.get("type"), b.get("id") or b.get("tool_use_id") or ""]
                                                 for b in m["content"]) if isinstance(m["content"], list) else "text"]
                              for m in r.get("messages", [])]) for r in model.requests)


def by_invocation(events: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for event in events:
        grouped.setdefault(event["invocation_id"], []).append(event)
    return grouped


def assert_contract(events: list[dict]) -> None:
    from anvil_schema import validate

    for event in events:
        validate("event", json.dumps(event))
        if not event["type"].startswith("run."):
            # Claude Code runs built-in tools itself, so nothing it records is
            # offered to replay as a trusted fixture.
            assert event["payload"]["replay_safe"] is False, event
    assert [e["sequence"] for e in events] == list(range(len(events)))
    for invocation, group in by_invocation(events).items():
        kinds = [e["type"] for e in group]
        for kind in ("model", "tool"):
            calls = [k for k in kinds if k.startswith(kind + ".")]
            if calls:
                assert calls[0] == f"{kind}.requested", (invocation, kinds)
                assert sum(k.endswith((".completed", ".failed")) for k in calls) == 1, (invocation, kinds)
                assert calls[-1] in (f"{kind}.completed", f"{kind}.failed"), (invocation, kinds)


EXPECTED_TOOL_PATHS = {
    "toolu_main_a": "root/mcp__inventory__lookup:toolu_main_a",
    "toolu_main_b": "root/mcp__inventory__lookup:toolu_main_b",
    "toolu_agent": "root/Agent:toolu_agent",
    "toolu_sub_1": "root/Agent:toolu_agent/mcp__inventory__lookup:toolu_sub_1",
    "toolu_sub_agent": "root/Agent:toolu_agent/Agent:toolu_sub_agent",
    "toolu_leaf_1": "root/Agent:toolu_agent/Agent:toolu_sub_agent/mcp__inventory__lookup:toolu_leaf_1",
}


# --- acceptance: instrumentation does not change outcomes -------------------


def test_instrumentation_preserves_sample_agent_outcome(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    runs = {}
    for name, policy in (("plain", None), ("captured", RedactionPolicy(allow=ALLOW_ALL))):
        box = Sandbox(tmp_path / name, AgentModel())
        with box:
            isolated_process_env(box.env())
            runs[name] = (run_agent(sdk, box, capture_policy=policy), box.model)

    (plain, plain_model), (captured, captured_model) = runs["plain"], runs["captured"]
    assert "error" not in plain and "error" not in captured
    assert trace(sdk, captured["messages"]) == trace(sdk, plain["messages"])
    assert trace(sdk, plain["messages"])["result"] == [["success", False, FINAL, 4]]
    assert sorted(captured["inventory"].calls) == sorted(plain["inventory"].calls) == ["A", "B", "L", "S"]
    assert captured["inventory"].overlapped and plain["inventory"].overlapped
    # The user's own hook still sees every call when capture hooks are merged in.
    assert sorted(captured["recorder"].tool_use_ids) == sorted(plain["recorder"].tool_use_ids) == sorted(
        EXPECTED_TOOL_PATHS)
    # The model received the same conversation through the relay.
    assert model_trace(captured_model) == model_trace(plain_model)
    assert not captured["capture"].errors


# --- acceptance: distinct logical invocation paths ---------------------------


def test_nested_subagents_and_parallel_tools_get_distinct_paths(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    box = Sandbox(tmp_path, AgentModel())
    with box:
        isolated_process_env(box.env())
        outcome = run_agent(sdk, box, capture_policy=RedactionPolicy(allow=ALLOW_ALL))

    capture, events = outcome["capture"], outcome["transport"].events
    assert_contract(events)
    invocations = capture.invocations()
    assert all(i["status"] == "completed" for i in invocations), invocations
    paths = [i["path"] for i in invocations]
    assert len(set(paths)) == len(paths) == len(invocations)
    assert len({i["invocation_id"] for i in invocations}) == len(invocations)
    tools = {i["tool_use_id"]: i for i in invocations if i["kind"] == "tool"}
    assert {use_id: i["path"] for use_id, i in tools.items()} == EXPECTED_TOOL_PATHS

    # Model calls are attributed to the agent that made them: the relay sees
    # the subagent id, and each agent numbers its own calls.
    models = sorted(i["path"] for i in invocations if i["kind"] == "model" and "/model." in i["path"])
    assert models == [
        "root/Agent:toolu_agent/Agent:toolu_sub_agent/model.0",
        "root/Agent:toolu_agent/Agent:toolu_sub_agent/model.1",
        "root/Agent:toolu_agent/model.0", "root/Agent:toolu_agent/model.1",
        "root/Agent:toolu_agent/model.2",
        "root/model.0", "root/model.1", "root/model.2",
    ]
    sample_models = [i for i in invocations if i["kind"] == "model" and i["message_id"]]
    assert len(sample_models) == len(box.model.requests)

    # Each tool call has its own invocation in the event stream: request and
    # completion share it, and no two calls share one.
    grouped = by_invocation(events)
    for use_id, invocation in tools.items():
        kinds = [e["type"] for e in grouped[invocation["invocation_id"]]]
        assert kinds == ["tool.requested", "tool.completed"], (use_id, kinds)
    # The parallel calls really overlapped: both were requested before either completed.
    order = [(e["type"], e["invocation_id"]) for e in events if e["type"].startswith("tool.")]
    a, b = tools["toolu_main_a"]["invocation_id"], tools["toolu_main_b"]["invocation_id"]
    first_done = min(order.index(("tool.completed", a)), order.index(("tool.completed", b)))
    assert order.index(("tool.requested", a)) < first_done and order.index(("tool.requested", b)) < first_done
    assert outcome["inventory"].overlapped
    # Session metadata and the result are captured as checkpoints.
    labels = [e["payload"].get("label") for e in events if e["type"] == "state.checkpoint"]
    assert labels == ["claude-agent-sdk.session", "claude-agent-sdk.result"]
    assert capture.session["session_id"] == capture.result["session_id"]
    assert capture.result["subtype"] == "success"
    assert not capture.errors


# --- acceptance: a canary secret never reaches SDK buffers or payloads -------


@pytest.mark.parametrize("opt_in", [True, False], ids=["all-content-allowed", "default-policy"])
def test_canary_in_tool_output_never_reaches_sdk_buffers_or_payloads(tmp_path, isolated_process_env, opt_in):
    from anvil import RedactionPolicy

    sdk = _sdk()
    policy = RedactionPolicy(allow=ALLOW_ALL if opt_in else (), patterns=(re.escape(CANARY),))
    box = Sandbox(tmp_path, AgentModel())
    with box:
        isolated_process_env(box.env())
        outcome = run_agent(sdk, box, capture_policy=policy, secret=CANARY)

    # The canary really was in the tool output: the model received it back.
    assert CANARY in box.model.tool_results_text()
    assert trace(sdk, outcome["messages"])["result"] == [["success", False, FINAL, 4]]
    buffered, sent = outcome["buffered"], outcome["transport"].bodies
    assert buffered and sent
    assert not [event for event in buffered if CANARY.encode() in event], "canary reached the SDK exporter buffer"
    assert not [body for body in sent if CANARY.encode() in body], "canary reached an exported payload"
    capture = outcome["capture"]
    assert CANARY not in json.dumps(capture.invocations()) + repr(vars(capture))
    events = outcome["transport"].events
    tool_results = [e for e in events if e["type"] == "tool.completed"]
    assert len(tool_results) == len(EXPECTED_TOOL_PATHS)
    if opt_in:
        # The opted-in result was captured, with the canary scrubbed in place.
        lookups = [e for e in tool_results if e["payload"]["tool_name"] == TOOL]
        assert all("[REDACTED]" in json.dumps(e["payload"]["result"]) for e in lookups)
        assert all(e["payload"]["replay_safe"] is False for e in lookups)
        assert any("[REDACTED]" in json.dumps(e["payload"]["request"])
                   for e in events if e["type"] == "model.requested")
    else:
        assert all(e["payload"]["result"] == "[REDACTED]" for e in tool_results)
    assert not capture.errors


# --- conformance: streaming ----------------------------------------------------


def test_streamed_model_calls_capture_ordered_chunks_and_assembled_response(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    box = Sandbox(tmp_path, AgentModel())
    with box:
        isolated_process_env(box.env())
        outcome = run_agent(sdk, box, capture_policy=RedactionPolicy(allow=ALLOW_ALL))

    events = outcome["transport"].events
    assert_contract(events)
    # Claude Code splits one response into one AssistantMessage per block.
    assistant: dict[str, list] = {}
    for message in outcome["messages"]:
        if isinstance(message, sdk.AssistantMessage):
            assistant.setdefault(message.message_id, []).extend(
                ["tool_use", b.id, b.input] if isinstance(b, sdk.ToolUseBlock) else ["text", b.text]
                for b in message.content)
    responses = {}
    streamed = 0
    for group in by_invocation(events).values():
        kinds = [e["type"] for e in group]
        if kinds[0] != "model.requested":
            continue
        request, terminal = group[0]["payload"], group[-1]
        assert terminal["type"] == "model.completed", kinds
        assert request["model"] == "claude-sonnet-4-5" and request["provider"] == "anthropic"
        assert request["request"]["stream"] is True
        response = terminal["payload"]["response"]
        chunks = [e["payload"] for e in group if e["type"] == "model.chunk"]
        # One chunk per stream event, in order, between request and completion;
        # chunk bodies are always omitted by the SDK policy.
        assert kinds == ["model.requested"] + ["model.chunk"] * len(chunks) + ["model.completed"]
        assert [c["chunk_index"] for c in chunks] == list(range(len(_stream_events(response))))
        assert all(c["chunk"] == "[REDACTED]" and c["replay_safe"] is False for c in chunks)
        # message_delta carries the final output token count (the stream sends 1).
        assert terminal["payload"]["usage"] == {"input_tokens": 3, "output_tokens": 1}
        assert response["usage"] == {"input_tokens": 3, "output_tokens": 1} and response["stop_reason"] in ("tool_use", "end_turn")
        responses[response["id"]] = [["tool_use", b["id"], b["input"]] if b["type"] == "tool_use"
                                     else ["text", b["text"]] for b in response["content"]]
        streamed += 1
    assert streamed == len(box.model.requests)
    # The assembled responses are what the SDK delivered (the nested leaf
    # agent's turns are not surfaced in the SDK stream, only to the relay).
    assert assistant and set(assistant) <= set(responses)
    assert all(responses[message_id] == blocks for message_id, blocks in assistant.items())
    messages = [e for e in events if e["type"] == "message.created"]
    assert {e["payload"]["role"] for e in messages} == {"user", "assistant", "tool"}


# --- conformance: errors -------------------------------------------------------


def test_model_and_tool_errors_are_captured_without_changing_the_outcome(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    runs = {}
    for name, policy in (("plain", None), ("captured", RedactionPolicy(allow=ALLOW_ALL))):
        # Request 1 fails mid-stream (Claude Code retries it); the leaf's tool raises.
        box = Sandbox(tmp_path / name, AgentModel(leaf_sku="FAIL", faults={1: ("midstream", None)}))
        with box:
            isolated_process_env(box.env())
            runs[name] = run_agent(sdk, box, capture_policy=policy)

    plain, captured = runs["plain"], runs["captured"]
    assert trace(sdk, captured["messages"]) == trace(sdk, plain["messages"])
    capture, events = captured["capture"], captured["transport"].events
    assert_contract(events)
    invocations = {i["invocation_id"]: i for i in capture.invocations()}
    grouped = by_invocation(events)
    failed_tools = [invocations[e["invocation_id"]] for e in events if e["type"] == "tool.failed"]
    assert [i["path"] for i in failed_tools] == [EXPECTED_TOOL_PATHS["toolu_leaf_1"]]
    assert failed_tools[0]["status"] == "failed"
    failed_models = [e for e in events if e["type"] == "model.failed"]
    assert len(failed_models) == 1
    failed = grouped[failed_models[0]["invocation_id"]]
    assert [e["type"] for e in failed][0] == "model.requested"
    assert "model.completed" not in [e["type"] for e in failed]
    assert invocations[failed_models[0]["invocation_id"]]["path"] == "root/model.0"
    assert invocations[failed_models[0]["invocation_id"]]["status"] == "failed"
    # The retry is a new invocation on its own path, and it completed.
    retried = [i for i in invocations.values() if i["path"] == "root/model.1"]
    assert retried and retried[0]["status"] == "completed"
    assert not capture.errors


def test_model_http_error_ends_the_run_the_same_way(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    runs = {}
    for name, policy in (("plain", None), ("captured", RedactionPolicy(allow=ALLOW_ALL))):
        # Every request is rejected, so the run cannot recover by retrying.
        box = Sandbox(tmp_path / name, AgentModel(faults={n: ("status", 400) for n in range(1, 50)}))
        with box:
            isolated_process_env(box.env())
            runs[name] = run_agent(sdk, box, capture_policy=policy)

    plain, captured = runs["plain"], runs["captured"]
    assert trace(sdk, captured["messages"]) == trace(sdk, plain["messages"])
    # The SDK raises the CLI's error result; capture neither hides nor changes it.
    assert plain["error"] == captured["error"]
    assert "API Error: 400" in plain["error"][1]
    events = captured["transport"].events
    assert_contract(events)
    grouped = by_invocation([e for e in events if e["type"].startswith("model.")])
    assert grouped and all([e["type"] for e in group] == ["model.requested", "model.failed"]
                           for group in grouped.values())
    # The SDK policy hides error detail; the adapter keeps the status apart.
    assert all(group[1]["payload"]["error"]["type"] == "agent_error" for group in grouped.values())
    invocations = captured["capture"].invocations()
    assert sorted(i["path"] for i in invocations) == [f"root/model.{n}" for n in range(len(grouped))]
    assert {i["status"] for i in invocations} == {"failed"}
    assert not captured["capture"].errors


def test_denied_tool_call_ends_from_its_tool_result(tmp_path, isolated_process_env):
    from anvil import RedactionPolicy

    sdk = _sdk()
    runs = {}
    for name, policy in (("plain", None), ("captured", RedactionPolicy(allow=ALLOW_ALL))):
        box = Sandbox(tmp_path / name, AgentModel())
        with box:
            isolated_process_env(box.env())
            runs[name] = run_agent(sdk, box, capture_policy=policy, deny=("toolu_sub_1",))

    plain, captured = runs["plain"], runs["captured"]
    assert "error" not in plain and "error" not in captured
    assert trace(sdk, captured["messages"]) == trace(sdk, plain["messages"])
    assert "S" not in captured["inventory"].calls
    capture, events = captured["capture"], captured["transport"].events
    assert_contract(events)
    [denied] = [i for i in capture.invocations() if i["tool_use_id"] == "toolu_sub_1"]
    assert denied["status"] == "failed" and denied["path"] == EXPECTED_TOOL_PATHS["toolu_sub_1"]
    group = by_invocation(events)[denied["invocation_id"]]
    assert [e["type"] for e in group] == ["tool.requested", "tool.failed"]
    # No failure hook fires for a denied call: the tool result message ends it.
    assert group[1]["payload"]["arguments"] is None
    assert not [i for i in capture.invocations() if i["status"] == "requested"]
    assert not capture.errors


# --- conformance: cancellation -------------------------------------------------


@pytest.mark.parametrize("phase", ["model-stream", "tool-call"])
def test_cancellation_fails_open_invocations_and_stops_the_relay(tmp_path, isolated_process_env, phase):
    from anvil import RedactionPolicy

    sdk = _sdk()
    if phase == "model-stream":
        model = AgentModel(faults={1: ("stall", None)})

        async def ready(outcome):
            await asyncio.to_thread(model.stalled.wait, 120)
    else:
        model = AgentModel()

        async def ready(outcome):
            await outcome["inventory"].blocked.wait()
    box = Sandbox(tmp_path, model)
    with box:
        isolated_process_env(box.env())
        outcome = run_agent(sdk, box, capture_policy=RedactionPolicy(allow=ALLOW_ALL),
                            block="A" if phase == "tool-call" else None, cancel_when=ready)

    assert outcome.get("cancelled") and "error" not in outcome
    assert not [m for m in outcome["messages"] if isinstance(m, sdk.ResultMessage)]
    capture, events = outcome["capture"], outcome["transport"].events
    assert_contract(events)
    invocations = capture.invocations()
    assert not [i for i in invocations if i["status"] == "requested"], invocations
    cancelled = [i for i in invocations if i["status"] == "cancelled"]
    if phase == "model-stream":
        assert [i["path"] for i in cancelled] == ["root/model.0"]
        group = by_invocation(events)[cancelled[0]["invocation_id"]]
        assert [e["type"] for e in group] == ["model.requested", "model.chunk", "model.failed"]
    else:
        paths = sorted(i["path"] for i in cancelled)
        assert EXPECTED_TOOL_PATHS["toolu_main_a"] in paths
        assert all(by_invocation(events)[i["invocation_id"]][-1]["type"] == "tool.failed" for i in cancelled)
    # The relay is gone: its port refuses connections and its thread ended.
    from urllib.parse import urlsplit

    relay_url = urlsplit(capture.relay_url)
    with pytest.raises(OSError):
        socket.create_connection((relay_url.hostname, relay_url.port), timeout=5).close()
    assert not [t for t in threading.enumerate() if t.name == "anvil-model-relay" and t.is_alive()]
    assert not capture.errors


# --- the relay alone: bytes pass through unchanged ----------------------------


def test_relay_forwards_bytes_unchanged_even_when_capture_cannot_parse(isolated_process_env):
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    _sdk()
    from anvil_claude_agent_sdk.relay import ModelRelay

    streams = {
        "/v1/messages": b"event: message_start\ndata: {not json\n\nevent: ping\ndata: {}\n\n",
        "/other/v1/messages": b"".join(
            f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()
            for e in _stream_events({"id": "msg_1", "type": "message", "role": "assistant", "model": "m",
                                     "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                                     "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})),
    }
    seen_headers: list[dict] = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(streams[self.path])
            self.close_connection = True

    class Call:
        def __init__(self):
            self.events, self.ending = [], None

        def chunk(self, event):
            self.events.append(event["type"])

        def completed(self, message):
            self.ending = ("completed", message["content"])

        def failed(self, code):
            self.ending = ("failed", code)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    calls: list[Call] = []

    def begin(body, agent_id):
        calls.append(Call())
        return calls[-1]

    relay = ModelRelay(f"http://127.0.0.1:{upstream.server_address[1]}", begin).start()
    try:
        for path, expected in streams.items():
            request = urllib.request.Request(relay.url + path, data=b'{"model": "m", "stream": true}',
                                             headers={"x-api-key": "dummy", "content-type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                assert response.read() == expected
    finally:
        relay.close()
        upstream.shutdown()
        upstream.server_close()
    assert calls[0].ending == ("failed", "unparsed_stream") and calls[0].events == []
    assert calls[1].ending == ("completed", [{"type": "text", "text": "hi"}])
    assert calls[1].events == [e["type"] for e in _stream_events({"content": [{"type": "text", "text": ""}],
                                                                  "stop_reason": "end_turn"})]
    # Credentials go upstream untouched; the relay only asks for no compression.
    assert len(seen_headers) == 2 and all(h["x-api-key"] == "dummy" and h["accept-encoding"] == "identity" for h in seen_headers)


def _nest(depth: int) -> object:
    value: object = "leaf"
    for _ in range(depth):
        value = {"a": value}
    return value


def test_capture_failure_never_changes_the_forwarded_model_call(isolated_process_env):
    """A payload the capture cannot record (here: nested past its depth
    limit) is forwarded byte for byte, recorded in ``capture.errors`` and
    raised when ``instrument`` exits; the invocation never breaks the
    request-first event order."""
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    sdk = _sdk()
    from anvil import AsyncAnvilClient, RedactionPolicy
    from anvil._types import uuid7

    from anvil_claude_agent_sdk import ADAPTER_VERSION, Ineligible
    from anvil_claude_agent_sdk.capture import ClaudeCapture

    message = {"id": "msg_deep", "type": "message", "role": "assistant", "model": "m",
               "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
               "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
    plain = _stream_events(message)
    deep = plain[:1] + [{"type": "ping", "extra": _nest(80)}] + plain[1:]
    streams = {"/v1/messages": plain, "/deep/v1/messages": deep}
    sent = {path: b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)
            for path, events in streams.items()}
    received: list[bytes] = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(sent[self.path])
            self.close_connection = True

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    deep_request = json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok", "extra": _nest(70)}]}]}).encode()
    plain_request = json.dumps({"model": "m", "stream": True,
                                "messages": [{"role": "user", "content": "hi"}]}).encode()
    calls = [("/v1/messages", deep_request), ("/deep/v1/messages", plain_request)]
    replies: list[bytes] = []
    transport = RecordingTransport()
    outcome: dict = {}

    def post(base: str) -> None:
        for path, body in calls:
            request = urllib.request.Request(base + path, data=body,
                                             headers={"x-api-key": "dummy", "content-type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                replies.append(response.read())

    async def main() -> None:
        async with AsyncAnvilClient(transport=transport, redaction=RedactionPolicy(allow=ALLOW_ALL)) as client:
            async with client.run("deep", run_id=uuid7(), stream_id=uuid7(), adapter="claude-agent-sdk",
                                  adapter_version=ADAPTER_VERSION) as run:
                capture = outcome["capture"] = ClaudeCapture(run)
                options = sdk.ClaudeAgentOptions(
                    env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{upstream.server_address[1]}"})
                with pytest.raises(Ineligible, match="capture failed"):
                    async with capture.instrument(options):
                        await asyncio.to_thread(post, capture.relay_url)
            await client.flush(10)

    try:
        asyncio.run(main())
    finally:
        upstream.shutdown()
        upstream.server_close()

    # Both calls went through untouched, in both directions.
    assert received == [deep_request, plain_request]
    assert replies == [sent["/v1/messages"], sent["/deep/v1/messages"]]
    capture = outcome["capture"]
    assert capture.errors == ["model.requested: Ineligible", "model.chunk: Ineligible"]
    events = transport.events
    assert_contract(events)
    models = {i["invocation_id"]: i for i in capture.invocations() if i["kind"] == "model"}
    assert len(models) == 2 and {i["status"] for i in models.values()} == {"failed"}
    grouped = by_invocation([e for e in events if e["type"].startswith("model.")])
    # The unrecordable request leaves its invocation without events, so no
    # chunk or ending precedes a model.requested.
    assert len(grouped) == 1
    [group] = grouped.values()
    kinds = [e["type"] for e in group]
    assert kinds == ["model.requested", "model.chunk", "model.failed"], kinds
    assert group[-1]["payload"]["error"]["type"] in ("capture_error", "agent_error")


def test_relay_guards_its_url_forwards_chunked_bodies_and_aborts_pending_upstream_calls(isolated_process_env):
    import http.client
    import urllib.error
    import urllib.parse
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    _sdk()
    from anvil_claude_agent_sdk.relay import ModelRelay

    reply = b'{"id": "msg_1", "type": "message", "content": []}'
    received: list[tuple[str, bytes]] = []
    stalled, released = threading.Event(), threading.Event()

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers["content-length"]))))
            if self.path.startswith("/stall"):
                # Never answer: wait until the relay drops the connection.
                stalled.set()
                self.connection.settimeout(60)
                if self.rfile.read(1) == b"":
                    released.set()
                return
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            self.close_connection = True

    class Raising:
        def chunk(self, event):
            raise RuntimeError("observer bug")

        completed = failed = chunk

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    bodies: list[dict] = []

    def begin(body, agent_id):
        bodies.append(body)
        return Raising()

    relay = ModelRelay(f"http://127.0.0.1:{upstream.server_address[1]}", begin).start()
    url = urllib.parse.urlsplit(relay.url)
    try:
        # The relay URL carries a random path token; anything else is refused
        # without reaching upstream or the capture.
        token = url.path.strip("/")
        assert len(token) >= 20
        for path in ("/v1/messages", f"/{token[:-1]}/v1/messages", f"/x{token}/v1/messages"):
            request = urllib.request.Request(f"http://{url.netloc}{path}", data=b'{"model": "m"}')
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(request, timeout=30)
            assert refused.value.code == 404
        assert received == [] and bodies == []

        # A chunked request body is forwarded whole, and an observer that
        # raises never changes what the client gets back.
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=30)
        connection.request("POST", url.path + "/v1/messages", body=iter([b'{"model": ', b'"m", "x": [1, 2]}']),
                           headers={"content-type": "application/json"}, encode_chunked=True)
        response = connection.getresponse()
        assert response.status == 200 and response.read() == reply
        connection.close()
        assert received == [("/v1/messages", b'{"model": "m", "x": [1, 2]}')]
        assert bodies == [{"model": "m", "x": [1, 2]}]

        # A call still waiting for upstream headers is aborted on close.
        def stall():
            request = urllib.request.Request(relay.url + "/stall/v1/messages", data=b'{"model": "m"}')
            try:
                urllib.request.urlopen(request, timeout=30).read()
            except Exception:  # noqa: BLE001 - the relay went away
                pass
        client = threading.Thread(target=stall, daemon=True)
        client.start()
        assert stalled.wait(30)
    finally:
        relay.close()
    assert released.wait(10), "the upstream request kept running after the relay closed"
    upstream.shutdown()
    upstream.server_close()


# --- the relay: forwarding never depends on the capture ------------------------

REPLY_MESSAGE = {"id": "msg_r", "type": "message", "role": "assistant", "model": "m",
                 "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                 "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}


def _sse(events: list[dict]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def _upstream(responses: dict[str, tuple[str, bytes]]):
    """A local upstream answering each path with a fixed content type and body.
    Returns the server and the request bodies it received."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received: list[bytes] = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["content-length"])))
            content_type, data = responses[self.path]
            self.send_response(200)
            self.send_header("content-type", content_type)
            if content_type != "text/event-stream":
                self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received


def _post(url: str, body: bytes) -> bytes | str:
    """The reply body, or the error that ended the call."""
    import urllib.request

    request = urllib.request.Request(url, data=body, headers={"x-api-key": "dummy",
                                                              "content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except Exception as exc:  # noqa: BLE001 - compared with the expected bytes
        return repr(exc)


def _captured(upstream_port: int, inside) -> dict:
    """Run ``inside(capture)`` in an instrumented block of a real capture whose
    model endpoint is ``upstream_port``. Returns the capture, the exception the
    block raised on exit and the events sent."""
    sdk = _sdk()
    from anvil import AsyncAnvilClient, RedactionPolicy
    from anvil._types import uuid7

    from anvil_claude_agent_sdk import ADAPTER_VERSION
    from anvil_claude_agent_sdk.capture import ClaudeCapture

    transport = RecordingTransport()
    outcome: dict = {"exit": None}

    async def main() -> None:
        async with AsyncAnvilClient(transport=transport, redaction=RedactionPolicy(allow=ALLOW_ALL)) as client:
            async with client.run("relay", run_id=uuid7(), stream_id=uuid7(), adapter="claude-agent-sdk",
                                  adapter_version=ADAPTER_VERSION) as run:
                capture = outcome["capture"] = ClaudeCapture(run)
                options = sdk.ClaudeAgentOptions(env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{upstream_port}"})
                try:
                    async with capture.instrument(options):
                        await inside(capture, True)
                except Exception as exc:  # noqa: BLE001 - asserted by the caller
                    outcome["exit"] = exc
                await inside(capture, False)
            await client.flush(10)

    asyncio.run(main())
    outcome["events"] = transport.events
    return outcome


def test_undecodable_upstream_stream_is_forwarded_whole_and_fails_the_capture(isolated_process_env):
    """A stream line that is not UTF-8 (a misbehaving gateway) reaches the
    client byte for byte; the capture records the failure instead."""
    _sdk()
    from anvil_claude_agent_sdk import Ineligible

    events = _stream_events(REPLY_MESSAGE)
    stream = _sse(events[:1]) + b'event: ping\ndata: {"type": "ping", "x": "caf\xe9"}\n\n' + _sse(events[1:])
    upstream, received = _upstream({"/v1/messages": ("text/event-stream", stream)})
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    request = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    replies: list = []

    async def inside(capture, active):
        if active:
            replies.append(await asyncio.to_thread(_post, capture.relay_url + "/v1/messages", request))

    try:
        outcome = _captured(upstream.server_address[1], inside)
    finally:
        upstream.shutdown()
        upstream.server_close()
    assert received == [request] and replies == [stream]
    capture = outcome["capture"]
    assert capture.errors == ["model.stream: UnicodeDecodeError"]
    assert isinstance(outcome["exit"], Ineligible)
    assert_contract(outcome["events"])
    [group] = by_invocation([e for e in outcome["events"] if e["type"].startswith("model.")]).values()
    assert [e["type"] for e in group] == ["model.requested", "model.chunk", "model.failed"]
    assert [i["status"] for i in capture.invocations()] == ["failed"]


@pytest.mark.parametrize("request_body, error", [
    (b'{"model": "m", "stream": true, "x": ' + b"9" * 5000 + b"}", "ValueError"),
    (b'{"model": "m", "stream": true, "x": ' + b"[" * 100000 + b"]" * 100000 + b"}", "RecursionError"),
    (b'[{"model": "m"}]', "ValueError"),
], ids=["5000-digit-int", "past-recursion-limit", "not-an-object"])
def test_request_the_capture_cannot_parse_is_forwarded_and_fails_the_capture(isolated_process_env,
                                                                             request_body, error):
    """A Messages request ``json.loads`` rejects is forwarded unchanged, and
    the capture fails instead of silently missing the call."""
    _sdk()
    from anvil_claude_agent_sdk import Ineligible

    stream = _sse(_stream_events(REPLY_MESSAGE))
    upstream, received = _upstream({"/v1/messages": ("text/event-stream", stream)})
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    replies: list = []

    async def inside(capture, active):
        if active:
            replies.append(await asyncio.to_thread(_post, capture.relay_url + "/v1/messages", request_body))

    try:
        outcome = _captured(upstream.server_address[1], inside)
    finally:
        upstream.shutdown()
        upstream.server_close()
    assert received == [request_body] and replies == [stream]
    assert outcome["capture"].errors == [f"model.request: {error}"]
    assert isinstance(outcome["exit"], Ineligible)
    assert_contract(outcome["events"])
    assert not [e for e in outcome["events"] if e["type"].startswith("model.")]


@pytest.mark.parametrize("reply, error", [
    (b"<html>gateway</html>", "JSONDecodeError"),
    (b"[1, 2]", "ValueError"),
], ids=["not-json", "not-an-object"])
def test_whole_response_the_capture_cannot_parse_is_forwarded_and_fails_the_capture(isolated_process_env,
                                                                                   reply, error):
    """A 2xx non-streamed response the capture cannot parse (a misbehaving
    gateway) reaches the client byte for byte; the capture records the
    failure and ends the call with ``model.failed``."""
    _sdk()
    from anvil_claude_agent_sdk import Ineligible

    upstream, received = _upstream({"/v1/messages": ("application/json", reply)})
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    request = json.dumps({"model": "m", "messages": []}).encode()
    replies: list = []

    async def inside(capture, active):
        if active:
            replies.append(await asyncio.to_thread(_post, capture.relay_url + "/v1/messages", request))

    try:
        outcome = _captured(upstream.server_address[1], inside)
    finally:
        upstream.shutdown()
        upstream.server_close()
    assert received == [request] and replies == [reply]
    capture = outcome["capture"]
    assert capture.errors == [f"model.response: {error}"]
    assert isinstance(outcome["exit"], Ineligible)
    assert_contract(outcome["events"])
    [group] = by_invocation([e for e in outcome["events"] if e["type"].startswith("model.")]).values()
    assert [e["type"] for e in group] == ["model.requested", "model.failed"]
    assert [i["status"] for i in capture.invocations()] == ["failed"]


def test_model_call_arriving_as_the_block_exits_keeps_request_first(isolated_process_env, monkeypatch):
    """A request still being recorded when ``instrument`` exits must not end
    up with a terminal event and no ``model.requested``."""
    _sdk()
    from anvil_claude_agent_sdk import capture as capture_module

    upstream, _ = _upstream({"/v1/messages": ("text/event-stream", _sse(_stream_events(REPLY_MESSAGE)))})
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    converting, release = threading.Event(), threading.Event()
    convert = capture_module.json_value

    def slow_json_value(value):
        # Hold the request body's conversion until the block has exited.
        if isinstance(value, dict) and "messages" in value:
            converting.set()
            assert release.wait(30)
        return convert(value)

    monkeypatch.setattr(capture_module, "json_value", slow_json_value)
    request = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    client = threading.Thread(target=lambda: None)

    async def inside(capture, active):
        nonlocal client
        if active:
            client = threading.Thread(target=_post, args=(capture.relay_url + "/v1/messages", request),
                                      daemon=True)
            client.start()
            assert await asyncio.to_thread(converting.wait, 30)
        else:
            # The block has exited; let the request's recording finish while
            # the run is still open.
            release.set()
            await asyncio.to_thread(client.join, 30)

    try:
        outcome = _captured(upstream.server_address[1], inside)
    finally:
        release.set()
        upstream.shutdown()
        upstream.server_close()
    assert not client.is_alive()
    assert_contract(outcome["events"])
    assert not [e for e in outcome["events"] if e["type"].startswith("model.")]
    capture = outcome["capture"]
    assert capture.errors == [] and outcome["exit"] is None
    assert [(i["path"], i["status"]) for i in capture.invocations()] == [("root/model.0", "abandoned")]


def test_relay_forwards_whatever_its_observer_does(isolated_process_env):
    """``begin`` or a stream observer that raises is reported and dropped;
    the client gets the upstream bytes either way."""
    _sdk()
    from anvil_claude_agent_sdk.relay import ModelRelay

    stream = _sse(_stream_events(REPLY_MESSAGE))
    reply = json.dumps(REPLY_MESSAGE).encode()
    upstream, received = _upstream({"/stream/v1/messages": ("text/event-stream", stream),
                                    "/json/v1/messages": ("application/json", reply)})
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    reports: list[tuple[str, str]] = []
    endings: list[str] = []

    class RaisingChunk:
        chunks = 0

        def chunk(self, event):
            self.chunks += 1
            raise RuntimeError("observer bug")

        def completed(self, message):
            endings.append("completed")

        def failed(self, code):
            endings.append(code)

    observers: list[RaisingChunk] = []

    def begin(body, agent_id):
        if body.get("model") == "raise":
            raise RuntimeError("begin bug")
        observers.append(RaisingChunk())
        return observers[-1]

    relay = ModelRelay(f"http://127.0.0.1:{upstream.server_address[1]}", begin,
                       lambda stage, exc: reports.append((stage, type(exc).__name__))).start()
    try:
        raising_begin = b'{"model": "raise", "stream": true}'
        assert _post(relay.url + "/json/v1/messages", raising_begin) == reply
        assert reports == [("model.request", "RuntimeError")]
        assert _post(relay.url + "/stream/v1/messages", raising_begin) == stream
        assert observers == []
        reports.clear()

        assert _post(relay.url + "/stream/v1/messages", b'{"model": "m", "stream": true}') == stream
        # The observer is dropped at its first failure and told why once.
        assert [o.chunks for o in observers] == [1]
        assert reports == [("model.observer", "RuntimeError")] and endings == ["capture_error"]
    finally:
        relay.close()
        upstream.shutdown()
        upstream.server_close()
    assert len(received) == 3


def test_relay_refuses_an_upstream_connection_that_completes_after_close(isolated_process_env, monkeypatch):
    """close() aborts sockets it knows; one still connecting when it runs is
    closed as soon as it opens, before any request is sent on it."""
    import socket as socket_module

    _sdk()
    from anvil_claude_agent_sdk.relay import ModelRelay

    upstream, received = _upstream({"/v1/messages": ("application/json", json.dumps(REPLY_MESSAGE).encode())})
    port = upstream.server_address[1]
    isolated_process_env({"NO_PROXY": "127.0.0.1"})
    connecting, closed = threading.Event(), threading.Event()
    create_connection = socket_module.create_connection

    def held_connection(address, *args, **kwargs):
        sock = create_connection(address, *args, **kwargs)
        if address[1] == port:
            # Connected, but the relay has not seen the socket yet.
            connecting.set()
            assert closed.wait(30)
        return sock

    monkeypatch.setattr(socket_module, "create_connection", held_connection)
    endings: list[str] = []

    class Call:
        def chunk(self, event):
            pass

        def completed(self, message):
            endings.append("completed")

        def failed(self, code):
            endings.append(code)

    relay = ModelRelay(f"http://127.0.0.1:{port}", lambda body, agent_id: Call()).start()
    client = threading.Thread(target=_post, args=(relay.url + "/v1/messages", b'{"model": "m"}'), daemon=True)
    try:
        client.start()
        assert connecting.wait(30)
        relay.close()
        closed.set()
        client.join(30)
        assert not client.is_alive()
    finally:
        closed.set()
        upstream.shutdown()
        upstream.server_close()
    assert received == [] and endings == ["cancelled"]
