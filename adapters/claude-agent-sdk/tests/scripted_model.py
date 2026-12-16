"""A local scripted stand-in for the Anthropic Messages API (stdlib only).

Claude Code reads ANTHROPIC_BASE_URL, so pointing it here substitutes the model
endpoint. Each request that offers the scripted tool gets one assistant turn:
a ``tool_use`` block first, then a final text once a ``tool_result`` for that
call is present. Any other request (side queries such as title generation)
gets a short text turn. Every request is recorded for assertions.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FINAL_TEXT = "scripted-final-answer"


class ScriptedModel:
    def __init__(self, tool_name: str, tool_input: dict) -> None:
        self.tool_name = tool_name
        self.tool_input = tool_input
        self.requests: list[dict] = []
        self.paths: list[str] = []
        self._lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"model": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "ScriptedModel":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def record(self, path: str, body: dict | None) -> None:
        with self._lock:
            self.paths.append(path)
            if body is not None:
                self.requests.append(body)

    def tool_requests(self) -> list[dict]:
        return [r for r in self.requests if self._offers_tool(r)]

    def _offers_tool(self, body: dict) -> bool:
        return any(t.get("name") == self.tool_name for t in body.get("tools") or [])

    def reply(self, body: dict) -> list[dict]:
        if not self._offers_tool(body):
            return [{"type": "text", "text": "ok"}]
        results = [
            block for message in body.get("messages", [])
            if message.get("role") == "user" and isinstance(message.get("content"), list)
            for block in message["content"] if block.get("type") == "tool_result"
        ]
        if results:
            return [{"type": "text", "text": FINAL_TEXT}]
        return [{
            "type": "tool_use", "id": "toolu_scripted_1",
            "name": self.tool_name, "input": self.tool_input,
        }]


class _Handler(BaseHTTPRequestHandler):
    model: ScriptedModel

    def log_message(self, *args) -> None:
        pass

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.model.record(self.path, None)
        self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "scripted"}})

    do_HEAD = do_GET

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        self.model.record(self.path, body)
        path = self.path.split("?", 1)[0]
        if path.endswith("/count_tokens"):
            self._send_json(200, {"input_tokens": 1})
            return
        if not path.endswith("/v1/messages"):
            self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "scripted"}})
            return
        content = self.model.reply(body)
        stop = "tool_use" if content[-1]["type"] == "tool_use" else "end_turn"
        message = {
            "id": f"msg_scripted_{len(self.model.requests)}", "type": "message",
            "role": "assistant", "model": body.get("model", "scripted"),
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if not body.get("stream"):
            self._send_json(200, message)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()
        for event in _stream_events(message):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        self.wfile.flush()
        self.close_connection = True


def _stream_events(message: dict) -> list[dict]:
    start = dict(message, content=[], stop_reason=None)
    events = [{"type": "message_start", "message": start}]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            events += [
                {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block["text"]}},
            ]
        else:
            events += [
                {"type": "content_block_start", "index": index,
                 "content_block": {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}},
                {"type": "content_block_delta", "index": index,
                 "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}},
            ]
        events.append({"type": "content_block_stop", "index": index})
    events += [
        {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]
    return events


class RefusingProxy:
    """An HTTP(S) proxy on 127.0.0.1 that records and refuses every request.

    Set as HTTPS_PROXY/HTTP_PROXY so any attempt to reach a non-local host is
    observed and never leaves the machine.
    """

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._socket = socket.create_server(("127.0.0.1", 0))
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._socket.getsockname()[1]}"

    def __enter__(self) -> "RefusingProxy":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._socket.close()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    line = conn.recv(4096).split(b"\r\n", 1)[0]
                    self.attempts.append(line.decode(errors="replace"))
                    conn.sendall(b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\n\r\n")
                except OSError:
                    pass
