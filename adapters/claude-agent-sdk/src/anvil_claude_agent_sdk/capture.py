"""Capture a Claude Agent SDK run as Anvil events through the Python capture SDK.

Three sources, each passive:

- a model-endpoint relay (``relay.py``) for every Messages request, its stream
  events and the assembled response;
- SDK hook callbacks that return ``{}`` (no decision) for user prompts and for
  built-in and MCP tool calls;
- the SDK message stream for messages, session metadata and the subagent ids
  that place a subagent's calls under its ``Agent`` call.

Every event goes through ``RunCapture.emit``, which applies the client's
``RedactionPolicy`` before the exporter, spool or transport sees it. The
adapter keeps no tool or model payload after emitting it: what it retains per
invocation is identifiers, tool names and logical paths, plus a tool call's
argument digest and each MCP tool's schema digest. ``session`` and ``result``
keep the init metadata and result summary.

Payloads are ``replay_safe: false`` unless the adapter can prove a replay can
substitute them (``replay.py``): the options disable every built-in tool
(``tools=[]``), and the call is a model call that offered only MCP tools of
the options' own servers, or a call to such a tool with its schema digest and
a recorded result. The messages and checkpoints of such a run are safe too.

A capture failure never changes the agent's run: it is recorded in
``errors`` and raised when ``instrument`` exits.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import math
import os
import re
import threading
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from typing import Any

import claude_agent_sdk as sdk
from anvil import Invocation, RunCapture
from anvil_schema.canonical import canonical_bytes

from . import Ineligible, check_version
from .relay import ModelRelay
from .replay import configured_servers, mcp_server, offered_tools, servable_result

ROOT = "root"
AGENT_TOOLS = frozenset({"Agent", "Task"})
# Session metadata copied from the SDK's init message; the rest (cwd, plugin
# paths, output style, key source) is environment detail, not run evidence.
_SESSION_KEYS = ("session_id", "claude_code_version", "model", "permissionMode", "tools",
                 "mcp_servers", "agents", "betas")
_RESULT_KEYS = ("subtype", "is_error", "num_turns", "session_id", "stop_reason", "duration_ms",
                "duration_api_ms", "total_cost_usd", "usage")
_PROVIDER_ROUTES = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_SEGMENT = re.compile(r"[^A-Za-z0-9_.:-]")


def json_value(value: Any) -> Any:
    """A detached JSON copy of SDK data. Dataclasses become tagged objects."""
    def convert(item: Any, depth: int) -> Any:
        if depth > 64:
            raise Ineligible("excessively nested SDK payload")
        if item is None or type(item) in (str, bool, int):
            return item
        if type(item) is float:
            return item if math.isfinite(item) else None
        if isinstance(item, (list, tuple)):
            return [convert(child, depth + 1) for child in item]
        if isinstance(item, dict):
            return {str(key): convert(child, depth + 1) for key, child in item.items()}
        if dataclasses.is_dataclass(item) and not isinstance(item, type):
            fields = {f.name: convert(getattr(item, f.name), depth + 1) for f in dataclasses.fields(item)}
            return {"type": _BLOCK_TYPES.get(type(item).__name__, type(item).__name__), **fields}
        raise Ineligible(f"unsupported SDK payload value: {type(item).__name__}")

    return convert(value, 0)


_BLOCK_TYPES = {
    "TextBlock": "text", "ThinkingBlock": "thinking", "ToolUseBlock": "tool_use",
    "ToolResultBlock": "tool_result", "ServerToolUseBlock": "server_tool_use",
    "ServerToolResultBlock": "server_tool_result",
}


def _segment(name: str, ident: str | None = None) -> str:
    text = _SEGMENT.sub("_", name if ident is None else f"{name}:{ident}")
    return text if text and text[0] not in ".:-" else "_" + text


@dataclasses.dataclass
class _Call:
    kind: str
    invocation: Invocation
    agent_id: str | None
    segment: str
    name: str | None = None
    tool_use_id: str | None = None
    message_id: str | None = None
    status: str = "requested"
    # Whether a replay can substitute this call; see ``replay.py``.
    replay_safe: bool = False
    # SHA-256 of a tool call's canonical arguments, never the arguments.
    arguments_sha256: str | None = None


class ClaudeCapture:
    """Capture one Claude Agent SDK conversation into an active ``RunCapture``.

    Use ``query()`` for ``claude_agent_sdk.query``. For ``ClaudeSDKClient``,
    enter ``instrument(options)``, construct the client with the returned
    options, and pass every received message to ``observe()``.

    ``model_chunks=False`` records no ``model.chunk`` events; the assembled
    response is still recorded. The capture SDK always omits chunk bodies, so
    a chunk event is never replay-safe and a run that has one never seals
    replay-eligible.
    """

    def __init__(self, run: RunCapture, *, model_chunks: bool = True) -> None:
        check_version()
        self._run = run
        self._model_chunks = model_chunks
        # Set by ``instrument``: the MCP servers a replay can substitute, and
        # whether the options disable every built-in tool.
        self._servers: frozenset[str] = frozenset()
        self._builtins_off = False
        self._digests: dict[str, str | None] = {}
        self._lock = threading.RLock()
        self._calls: dict[str, _Call] = {}
        self._tools: dict[str, str] = {}
        self._agents: dict[str, str] = {}
        self._agent_scopes: dict[str, Invocation] = {}
        self._model_ordinals: dict[str | None, int] = {}
        self._relayed: set[str] = set()
        self._active = False
        # The status open invocations end with once ``instrument`` exits; a
        # model call that begins after that opens with it and emits nothing.
        self._closing: str | None = None
        self.relay_url: str | None = None
        self.errors: list[str] = []
        self.session: dict[str, Any] | None = None
        self.result: dict[str, Any] | None = None

    # -- public API ---------------------------------------------------------

    async def query(self, *, prompt: Any, options: sdk.ClaudeAgentOptions | None = None,
                    ) -> AsyncIterator[sdk.Message]:
        """``claude_agent_sdk.query`` with capture. Messages are yielded unchanged."""
        async with self.instrument(options or sdk.ClaudeAgentOptions()) as instrumented:
            async with aclosing(sdk.query(prompt=prompt, options=instrumented)) as messages:
                async for message in messages:
                    self.observe(message)
                    yield message

    @asynccontextmanager
    async def instrument(self, options: sdk.ClaudeAgentOptions,
                         ) -> AsyncIterator[sdk.ClaudeAgentOptions]:
        """Options that route the model endpoint through the capture relay and
        add passive capture hooks. Open invocations fail when the block exits."""
        if self._active:
            raise Ineligible("a capture is already instrumenting a conversation")
        if options.cli_path is not None:
            raise Ineligible("only the bundled Claude Code is a verified capture target")
        env = {**os.environ, **options.env}
        if any(env.get(name) not in (None, "", "0", "false") for name in _PROVIDER_ROUTES):
            raise Ineligible("model calls routed to a cloud provider bypass the capture relay")
        upstream = env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        # ``tools=[]`` is the only configuration that offers the model no
        # built-in tool; anything else leaves every payload replay-unsafe.
        self._servers = configured_servers(options.mcp_servers)
        self._builtins_off = options.tools == []
        self._digests = {}
        relay = ModelRelay(upstream, self._begin_model, self._relay_failed).start()
        self._active, self._closing, self.relay_url = True, None, relay.url
        cancelled = False
        try:
            yield dataclasses.replace(
                options, env={**options.env, "ANTHROPIC_BASE_URL": relay.url},
                hooks=self._hooks(options.hooks or {}),
            )
        except BaseException as exc:
            cancelled = _is_cancellation(exc)
            raise
        finally:
            # Fail what is still open first, so a relay thread that the close
            # wakes up cannot report a different ending.
            self._close_open("cancelled" if cancelled else "abandoned")
            relay.close()
            self._active = False
            if self.errors:
                # Whatever the caller does with the exception, the run keeps
                # an unsafe event, so a capture with a hole never seals eligible.
                self._guard("capture", self._emit, "state.checkpoint", {
                    "label": "claude-agent-sdk.capture_failed", "state": {"errors": len(self.errors)}})
        if self.errors:
            raise Ineligible("capture failed: " + "; ".join(self.errors))

    def observe(self, message: sdk.Message) -> None:
        """Record one SDK message. Call for every message, in stream order.
        A capture failure is recorded and raised when ``instrument`` exits."""
        self._guard(type(message).__name__, self._observe, message)

    def _observe(self, message: sdk.Message) -> None:
        if isinstance(message, sdk.AssistantMessage):
            self._assistant(message)
        elif isinstance(message, sdk.UserMessage):
            self._user(message)
        elif isinstance(message, sdk.ResultMessage):
            self.result = {key: json_value(getattr(message, key)) for key in _RESULT_KEYS}
            self._emit("state.checkpoint", {"label": "claude-agent-sdk.result", "state": self.result},
                       replay_safe=self._replayable)
        elif isinstance(message, sdk.SystemMessage):
            self._system(message)

    def invocations(self) -> list[dict[str, Any]]:
        """Correlation for every captured invocation, kept apart from the
        closed v1 envelope: logical path, kind, status and SDK identifiers."""
        with self._lock:
            return [{
                "invocation_id": invocation_id, "kind": call.kind, "path": self._path(call),
                "status": call.status, "agent_id": call.agent_id, "name": call.name,
                "tool_use_id": call.tool_use_id, "message_id": call.message_id,
            } for invocation_id, call in self._calls.items()]

    def path(self, invocation_id: str) -> str:
        with self._lock:
            return self._path(self._calls[invocation_id])

    # -- logical paths -------------------------------------------------------

    def _path(self, call: _Call) -> str:
        return self._agent_path(call.agent_id, 0) + "/" + call.segment

    def _agent_path(self, agent_id: str | None, depth: int) -> str:
        if agent_id is None:
            return ROOT
        if depth > 32:
            raise Ineligible("subagent nesting is cyclic or too deep")
        tool_use_id = self._agents.get(agent_id)
        parent = self._calls.get(self._tools.get(tool_use_id or "", ""))
        if parent is None:
            raise Ineligible(f"subagent {agent_id} has no observed parent call")
        return self._agent_path(parent.agent_id, depth + 1) + "/" + parent.segment

    # -- emission ------------------------------------------------------------

    @property
    def _replayable(self) -> bool:
        """Whether this run can be replay-safe at all: built-in tools are off."""
        return self._builtins_off

    def _emit(self, kind: str, payload: dict[str, Any], invocation: Invocation | None = None,
              *, replay_safe: bool = False) -> None:
        # Unsafe unless the caller proved otherwise: Claude Code runs built-in
        # tools itself and no hook can substitute them (docs/claude-agent-sdk.md),
        # so only calls inside the substitution boundary may become fixtures.
        # The capture SDK still clears the flag for any payload it redacts.
        with self._lock:
            self._run.emit(kind, {**payload, "replay_safe": replay_safe},  # type: ignore[arg-type]
                           invocation=invocation)

    def _guard(self, action: str, function, *args) -> bool:
        """Run capture work from a thread or hook; record, never raise, failures.
        Build payloads inside ``function``, so their failures are caught too."""
        try:
            function(*args)
        except Exception as exc:  # noqa: BLE001 - surfaced when instrument() exits
            with self._lock:
                self.errors.append(f"{action}: {type(exc).__name__}")
            return False
        return True

    def _open(self, call: _Call) -> None:
        self._calls[call.invocation.invocation_id] = call

    def _finish(self, call: _Call, kind: str, payload: dict[str, Any], status: str,
                *, replay_safe: bool = False) -> None:
        with self._lock:
            if call.status != "requested":
                return
            call.status = status
            self._emit(kind, payload, call.invocation, replay_safe=replay_safe)

    def _close_open(self, status: str) -> None:
        with self._lock:
            self._closing = status
            open_calls = [call for call in self._calls.values() if call.status == "requested"]
        for call in open_calls:
            error = {"type": status, "message": ""}
            if call.kind == "model":
                payload = {"model": call.name or "unknown", "error": error}
            else:
                payload = {"tool_name": call.name, "arguments": None, "error": error}
            self._guard("close", self._finish, call, f"{call.kind}.failed", payload, status)

    # -- model calls (relay threads) ----------------------------------------

    def _begin_model(self, body: dict[str, Any], agent_id: str | None) -> "_ModelCall":
        """Open a model invocation for the relay. Never raises into it."""
        handle = _ModelCall(self)
        self._guard("model.requested", handle.begin, body, agent_id)
        return handle

    def _relay_failed(self, stage: str, exc: Exception) -> None:
        """The relay could not observe a model call: an unparsable request or
        stream, or an observer failure. The call itself was forwarded."""
        with self._lock:
            self.errors.append(f"{stage}: {type(exc).__name__}")

    # -- hooks ---------------------------------------------------------------

    def _hooks(self, existing: dict) -> dict:
        callbacks = {
            "UserPromptSubmit": self._prompt_hook, "PreToolUse": self._pre_tool_hook,
            "PostToolUse": self._post_tool_hook, "PostToolUseFailure": self._tool_failure_hook,
        }
        merged = {event: list(matchers) for event, matchers in existing.items()}
        for event, callback in callbacks.items():
            merged.setdefault(event, []).append(sdk.HookMatcher(matcher=None, hooks=[callback]))
        return merged

    async def _prompt_hook(self, data: dict, tool_use_id: str | None, context: Any) -> dict:
        self._guard("UserPromptSubmit", lambda: self._emit(
            "message.created", {"role": "user", "content": json_value(data.get("prompt"))},
            replay_safe=self._replayable))
        return {}

    async def _pre_tool_hook(self, data: dict, tool_use_id: str | None, context: Any) -> dict:
        self._guard("PreToolUse", self._tool_requested, data)
        return {}

    async def _post_tool_hook(self, data: dict, tool_use_id: str | None, context: Any) -> dict:
        self._guard("PostToolUse", self._tool_completed, data)
        return {}

    async def _tool_failure_hook(self, data: dict, tool_use_id: str | None, context: Any) -> dict:
        self._guard("PostToolUseFailure", self._tool_failed, data)
        return {}

    def _tool_requested(self, data: dict) -> None:
        use_id, name = data["tool_use_id"], data["tool_name"]
        # Built before the invocation opens: an unrecordable payload must not
        # leave an open call whose ending would precede any tool.requested.
        arguments = json_value(data.get("tool_input"))
        payload: dict[str, Any] = {"tool_name": name, "arguments": arguments}
        with self._lock:
            if use_id in self._tools:
                raise Ineligible("a tool_use_id was requested twice; causal identity is ambiguous")
            # The digest of the schema the model was offered for this MCP tool,
            # recorded whenever it is known. A call is substitutable only with
            # one, and with arguments the fixture server can match (an MCP
            # ``arguments`` object).
            digest = self._digests.get(name) if mcp_server(name, self._servers) else None
            if digest is not None:
                payload["arguments_schema_digest"] = digest
            arguments_sha256 = _sha256(arguments)
            call = _Call("tool", self._run.invocation(), data.get("agent_id"), _segment(name, use_id),
                         name=name, tool_use_id=use_id, arguments_sha256=arguments_sha256,
                         replay_safe=(self._replayable and digest is not None
                                      and isinstance(arguments, dict) and arguments_sha256 is not None))
            self._open(call)
            self._tools[use_id] = call.invocation.invocation_id
            self._emit("tool.requested", payload, call.invocation, replay_safe=call.replay_safe)

    def _pending_tool(self, use_id: str) -> _Call:
        with self._lock:
            call = self._calls.get(self._tools.get(use_id, ""))
        if call is None:
            raise Ineligible("tool completion has no pending request")
        return call

    def _tool_completed(self, data: dict) -> None:
        call = self._pending_tool(data["tool_use_id"])
        response = json_value(data.get("tool_response"))
        if call.name in AGENT_TOOLS and isinstance(response, dict) and isinstance(response.get("agentId"), str):
            with self._lock:
                self._agents.setdefault(response["agentId"], data["tool_use_id"])
        arguments = json_value(data.get("tool_input"))
        payload = {"tool_name": call.name, "arguments": arguments, "result": response}
        if type(data.get("duration_ms")) is int and data["duration_ms"] >= 0:
            payload["duration_ms"] = data["duration_ms"]
        # A replay serves the result for the arguments the call was requested
        # with; a hook or permission callback that changed them breaks that.
        safe = (call.replay_safe and servable_result(response)
                and _sha256(arguments) == call.arguments_sha256)
        self._finish(call, "tool.completed", payload, "completed", replay_safe=safe)

    def _tool_failed(self, data: dict) -> None:
        call = self._pending_tool(data["tool_use_id"])
        status = "cancelled" if data.get("is_interrupt") else "failed"
        self._finish(call, "tool.failed", {
            "tool_name": call.name, "arguments": json_value(data.get("tool_input")),
            "error": {"type": "tool_interrupted" if status == "cancelled" else "tool_error", "message": ""},
        }, status)

    # -- message stream ------------------------------------------------------

    def _scope(self, parent_tool_use_id: str | None) -> Invocation | None:
        """Messages of a subagent share one scope per parent Agent call."""
        if parent_tool_use_id is None:
            return None
        with self._lock:
            scope = self._agent_scopes.get(parent_tool_use_id)
            if scope is None:
                scope = self._agent_scopes[parent_tool_use_id] = self._run.invocation()
            return scope

    def _assistant(self, message: sdk.AssistantMessage) -> None:
        synthetic = message.error is not None or message.model == "<synthetic>"
        if message.message_id is not None and not synthetic and message.message_id not in self._relayed:
            with self._lock:
                self.errors.append("a model response bypassed the capture relay")
        self._emit("message.created", {"role": "assistant", "content": {
            "blocks": json_value(message.content), "model": message.model,
            "message_id": message.message_id, "parent_tool_use_id": message.parent_tool_use_id,
            "stop_reason": message.stop_reason, "error": message.error,
            "usage": json_value(message.usage),
        }}, self._scope(message.parent_tool_use_id), replay_safe=self._replayable)

    def _user(self, message: sdk.UserMessage) -> None:
        blocks = message.content if isinstance(message.content, list) else []
        results = [block for block in blocks if isinstance(block, sdk.ToolResultBlock)]
        self._emit("message.created", {
            "role": "tool" if results else "user",
            "content": {"blocks": json_value(message.content), "parent_tool_use_id": message.parent_tool_use_id},
        }, self._scope(message.parent_tool_use_id), replay_safe=self._replayable)
        # A tool result without a Post hook (a denied or blocked call) ends the
        # pending invocation; the CLI answers each Post hook before it sends
        # the result message, so a hooked completion is never preempted.
        for block in results:
            with self._lock:
                call = self._calls.get(self._tools.get(block.tool_use_id, ""))
            if call is not None and call.status == "requested":
                self._finish(call, "tool.failed" if block.is_error else "tool.completed", {
                    "tool_name": call.name, "arguments": None,
                    **({"error": {"type": "tool_error", "message": ""}} if block.is_error
                       else {"result": json_value(block.content)}),
                }, "failed" if block.is_error else "completed")

    def _system(self, message: sdk.SystemMessage) -> None:
        data = message.data
        if message.subtype == "init":
            self.session = {key: json_value(data[key]) for key in _SESSION_KEYS if key in data}
            # The tools Claude Code loaded: all must be substitutable MCP tools.
            tools = self.session.get("tools")
            safe = self._replayable and isinstance(tools, list) and all(
                mcp_server(tool, self._servers) for tool in tools)
            self._emit("state.checkpoint", {"label": "claude-agent-sdk.session", "state": self.session},
                       replay_safe=safe)
        elif message.subtype == "task_started" and isinstance(data.get("task_id"), str) \
                and isinstance(data.get("tool_use_id"), str):
            with self._lock:
                self._agents.setdefault(data["task_id"], data["tool_use_id"])


class _ModelCall:
    """The relay's handle on one model invocation. Never raises into the relay.

    The invocation opens together with its ``model.requested``, under the
    capture lock, so whatever ends it (the relay, a capture failure or
    ``instrument`` exiting) comes after its request. A request that cannot be
    recorded is recorded in ``capture.errors`` and its invocation gets no
    events. A later capture failure ends it with ``model.failed``. The relay
    forwards the call regardless.
    """

    def __init__(self, capture: ClaudeCapture) -> None:
        self._capture: ClaudeCapture = capture
        self._call: _Call | None = None
        self._index = 0

    def begin(self, body: dict[str, Any], agent_id: str | None) -> None:
        capture = self._capture
        model = body.get("model") if isinstance(body.get("model"), str) and body["model"] else "unknown"
        # Built before the invocation opens: an unrecordable request, or one
        # that is still being converted when instrument() exits, must not
        # leave an open call whose ending would precede any model.requested.
        failure: Exception | None = None
        try:
            payload = {"model": model, "provider": "anthropic", "request": json_value(body)}
            safe, digests = offered_tools(body, capture._servers)
        except Exception as exc:  # noqa: BLE001 - raised below, once the call is accounted for
            failure = exc
        with capture._lock:
            ordinal = capture._model_ordinals.get(agent_id, 0)
            capture._model_ordinals[agent_id] = ordinal + 1
            call = _Call("model", capture._run.invocation(), agent_id, f"model.{ordinal}", name=model)
            if capture._closing is not None:
                call.status = capture._closing
            elif failure is not None:
                call.status = "failed"
            capture._open(call)
            if call.status == "requested":
                # A tool offered with two different schemas has no digest.
                for name, digest in digests.items():
                    if capture._digests.setdefault(name, digest) != digest:
                        capture._digests[name] = None
                call.replay_safe = safe and capture._replayable
                try:
                    capture._emit("model.requested", payload, call.invocation, replay_safe=call.replay_safe)
                except Exception:
                    call.status = "failed"
                    raise
                self._call = call
        if failure is not None:
            raise failure

    def _record(self, action: str, function, *args) -> None:
        if self._call is not None and not self._capture._guard(action, function, *args):
            self._abandon()

    def _abandon(self) -> None:
        """End the invocation after a capture failure. ``_call`` is set only
        once its model.requested was emitted, so request first holds."""
        call, capture = self._call, self._capture
        if call is None or call.status != "requested":
            return
        capture._guard("model.failed", capture._finish, call, "model.failed", {
            "model": call.name or "unknown", "error": {"type": "capture_error", "message": ""},
        }, "failed")

    def chunk(self, event: dict[str, Any]) -> None:
        self._record("model.chunk", self._chunk, event)

    def _chunk(self, event: dict[str, Any]) -> None:
        call, capture = self._call, self._capture
        if event.get("type") == "message_start":
            message_id = (event.get("message") or {}).get("id")
            if isinstance(message_id, str):
                with capture._lock:
                    call.message_id = message_id
                    capture._relayed.add(message_id)
        index, self._index = self._index, self._index + 1
        if call.status == "requested" and capture._model_chunks:
            payload = {"chunk_index": index, "chunk": json_value(event)}
            with capture._lock:
                if call.status == "requested":
                    capture._emit("model.chunk", payload, call.invocation)

    def completed(self, message: dict[str, Any]) -> None:
        self._record("model.completed", self._completed, message)

    def _completed(self, message: dict[str, Any]) -> None:
        call, capture = self._call, self._capture
        if isinstance(message.get("id"), str):
            with capture._lock:
                call.message_id = message["id"]
                capture._relayed.add(message["id"])
        payload: dict[str, Any] = {"model": call.name or "unknown", "response": json_value(message)}
        usage = message.get("usage")
        if isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0
                                           for k in ("input_tokens", "output_tokens")):
            payload["usage"] = {"input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"]}
        capture._finish(call, "model.completed", payload, "completed", replay_safe=call.replay_safe)

    def failed(self, code: str) -> None:
        self._record("model.failed", self._failed, code)

    def _failed(self, code: str) -> None:
        call = self._call
        self._capture._finish(call, "model.failed", {
            "model": call.name or "unknown", "error": {"type": code, "message": ""},
        }, "cancelled" if code == "cancelled" else "failed")


def _sha256(value: Any) -> str | None:
    """The digest of a value's canonical JSON, or ``None`` if it has none."""
    try:
        return hashlib.sha256(canonical_bytes(value)).hexdigest()
    except (ValueError, RecursionError):
        return None


def _is_cancellation(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt))
