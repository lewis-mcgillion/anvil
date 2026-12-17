"""The sample agent for the capture adapter conformance tests (stdlib + SDK).

``AgentModel`` is a scripted Anthropic Messages endpoint on 127.0.0.1, built on
the spike's ``scripted_model`` stream encoding. It drives one sample agent:

- the main agent calls ``mcp__inventory__lookup`` twice in parallel (SKUs A
  and B), then delegates to the ``helper`` subagent, then answers;
- ``helper`` looks up SKU S and delegates to the nested ``leaf`` subagent;
- ``leaf`` looks up SKU L (or ``FAIL`` to make the tool raise).

Faults are scripted per request number: an HTTP error status, an error event
in the middle of a stream, or a stream that stalls until released.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scripted_model import RefusingProxy, _stream_events

MODEL = "claude-sonnet-4-5"
TOOL = "mcp__inventory__lookup"
HELPER = "HELPER-TASK find S"
LEAF = "LEAF-TASK find L"
FINAL = "sample-final-answer"


def _results(message: dict) -> list[str]:
    content = message.get("content")
    if message.get("role") != "user" or not isinstance(content, list):
        return []
    return [b["tool_use_id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]


def _use(use_id: str, name: str, payload: dict) -> dict:
    return {"type": "tool_use", "id": use_id, "name": name, "input": payload}


def _agent(use_id: str, kind: str, prompt: str) -> dict:
    return _use(use_id, "Agent", {"description": kind, "prompt": prompt, "subagent_type": kind,
                                  "run_in_background": False})


def script(body: dict, leaf_sku: str = "L") -> list[dict]:
    """The sample agent's next assistant turn for one Messages request."""
    messages = body.get("messages") or []
    if not any(t.get("name") == TOOL for t in body.get("tools") or []) or not messages:
        return [{"type": "text", "text": "ok"}]
    first, results = json.dumps(messages[0]), _results(messages[-1])
    if LEAF in first:
        return [{"type": "text", "text": "leaf-done"}] if results else [
            _use("toolu_leaf_1", TOOL, {"sku": leaf_sku})]
    if HELPER in first:
        if "toolu_sub_1" in results:
            return [_agent("toolu_sub_agent", "leaf", LEAF)]
        if results:
            return [{"type": "text", "text": "helper-done"}]
        return [_use("toolu_sub_1", TOOL, {"sku": "S"})]
    if len(messages) == 1:
        return [_use("toolu_main_a", TOOL, {"sku": "A"}), _use("toolu_main_b", TOOL, {"sku": "B"})]
    if "toolu_main_a" in results:
        return [_agent("toolu_agent", "helper", HELPER)]
    return [{"type": "text", "text": FINAL}]


class AgentModel:
    """Scripted Messages endpoint. ``faults`` maps a 1-based request number
    (counting ``/v1/messages`` requests that offer the sample tool) to
    ``("status", code)``, ``("midstream", None)`` or ``("stall", None)``."""

    def __init__(self, leaf_sku: str = "L", faults: dict | None = None) -> None:
        self.leaf_sku = leaf_sku
        self.faults = dict(faults or {})
        self.requests: list[dict] = []
        self.stalled = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self._count = 0
        handler = type("Handler", (_Handler,), {"model": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "AgentModel":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()

    def admit(self, body: dict) -> tuple | None:
        with self._lock:
            self.requests.append(body)
            if not any(t.get("name") == TOOL for t in body.get("tools") or []):
                return None
            self._count += 1
            return self.faults.get(self._count)

    def tool_results_text(self) -> str:
        return json.dumps([b for r in self.requests for m in r.get("messages", [])
                           if m.get("role") == "user" and isinstance(m.get("content"), list)
                           for b in m["content"] if b.get("type") == "tool_result"])


class _Handler(BaseHTTPRequestHandler):
    model: AgentModel
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.loads(raw or b"{}")
        path = self.path.split("?", 1)[0]
        if path.endswith("/count_tokens"):
            self._json(200, {"input_tokens": 1})
            return
        if not path.endswith("/v1/messages"):
            self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": "scripted"}})
            return
        fault = self.model.admit(body)
        if fault and fault[0] == "status":
            self._json(fault[1], {"type": "error", "error": {
                "type": "invalid_request_error" if fault[1] == 400 else "overloaded_error",
                "message": "scripted failure"}})
            return
        content = script(body, self.model.leaf_sku)
        message = {
            "id": f"msg_sample_{len(self.model.requests)}", "type": "message", "role": "assistant",
            "model": body.get("model", MODEL), "content": content,
            "stop_reason": "tool_use" if content[-1]["type"] == "tool_use" else "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 2},
        }
        if not body.get("stream"):
            self._json(200, message)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        events = _stream_events(message)
        if fault and fault[0] == "midstream":
            events = events[:2] + [{"type": "error", "error": {
                "type": "overloaded_error", "message": "scripted mid-stream failure"}}]
        for index, event in enumerate(events):
            if fault and fault[0] == "stall" and index == 1:
                self.wfile.flush()
                self.model.stalled.set()
                self.model.release.wait(60)
                break
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        self.close_connection = True


class Sandbox:
    """Fresh HOME/CLAUDE_CONFIG_DIR, the scripted model and a refusing proxy."""

    def __init__(self, root: Path, model: AgentModel) -> None:
        self.root = root
        self.home, self.config, self.work = root / "home", root / "config", root / "work"
        for path in (self.home, self.config, self.work):
            path.mkdir(parents=True)
        self.model, self.proxy = model, RefusingProxy()

    def __enter__(self) -> "Sandbox":
        self.model.__enter__()
        self.proxy.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        self.proxy.__exit__(*exc)
        self.model.__exit__(*exc)

    def env(self) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join(p for p in ("/usr/local/bin", "/usr/bin", "/bin") if Path(p).is_dir()),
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
            "ENABLE_TOOL_SEARCH": "false",
        }

    def assert_local_only(self) -> None:
        """Fail, never skip, if anything tried to reach a non-local host."""
        assert not self.proxy.attempts, f"isolation failure: non-local attempts {self.proxy.attempts}"


def options(sdk, box: Sandbox, lookup_result, *, hooks=None, **extra):
    """The sample agent: one in-process MCP tool and two nested subagents."""
    from mcp.types import ToolAnnotations

    @sdk.tool("lookup", "Look up stock for a SKU.", {"sku": str},
              annotations=ToolAnnotations(readOnlyHint=True))
    async def lookup(args):
        return await lookup_result(args["sku"])

    return sdk.ClaudeAgentOptions(
        cwd=str(box.work), model=MODEL, env=box.env(), setting_sources=[],
        mcp_servers={"inventory": sdk.create_sdk_mcp_server("inventory", tools=[lookup])},
        allowed_tools=[TOOL, "Agent"], hooks=hooks or {},
        agents={
            "helper": sdk.AgentDefinition(description="helper", prompt="You help.", tools=[TOOL, "Agent"]),
            "leaf": sdk.AgentDefinition(description="leaf", prompt="You look up.", tools=[TOOL]),
        },
        **extra,
    )

