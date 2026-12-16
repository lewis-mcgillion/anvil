"""A passive model-endpoint relay on 127.0.0.1 (stdlib only).

Claude Code reads ``ANTHROPIC_BASE_URL``. Pointing it here lets the adapter
observe each complete Messages request and its streamed response, which no
hook or transcript exposes (docs/claude-agent-sdk.md). The relay forwards the
request bytes and the response bytes unchanged; it only reads them.

Request headers (credentials included) are forwarded upstream and never
handed to the observer. The observer receives parsed bodies, stream events and
the assembled message, and must redact them before retaining anything.
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol

# Hop-by-hop or length headers the relay must not copy across a connection.
_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding",
    "content-encoding",
})
AGENT_HEADER = "x-claude-code-agent-id"
UPSTREAM_TIMEOUT = 600


class Call(Protocol):
    """One observed model call. Methods are called from relay threads."""

    def chunk(self, event: dict[str, Any]) -> None: ...

    def completed(self, message: dict[str, Any]) -> None: ...

    def failed(self, code: str) -> None: ...


Begin = Callable[[dict[str, Any], "str | None"], Call]


class _Assembler:
    """Rebuild the final message from Messages API stream events."""

    def __init__(self) -> None:
        self.message: dict[str, Any] | None = None
        self.done = False
        self.error = False
        self._json: dict[int, str] = {}

    def feed(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "message_start":
            self.message = dict(event.get("message") or {}, content=[])
        elif kind == "error":
            self.error = True
        elif self.message is None:
            return
        elif kind == "content_block_start":
            index = event["index"]
            content = self.message["content"]
            while len(content) <= index:
                content.append(None)
            content[index] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = self.message["content"][event["index"]], event["delta"]
            kind = delta.get("type")
            if kind == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif kind == "input_json_delta":
                self._json[event["index"]] = self._json.get(event["index"], "") + delta["partial_json"]
            elif kind == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif kind == "signature_delta":
                block["signature"] = delta["signature"]
            elif kind == "citations_delta":
                block.setdefault("citations", []).append(delta["citation"])
        elif kind == "content_block_stop":
            partial = self._json.pop(event["index"], None)
            if partial is not None:
                self.message["content"][event["index"]]["input"] = json.loads(partial) if partial else {}
        elif kind == "message_delta":
            self.message.update(event.get("delta") or {})
            usage = dict(self.message.get("usage") or {})
            usage.update(event.get("usage") or {})
            self.message["usage"] = usage
        elif kind == "message_stop":
            self.done = True


class ModelRelay:
    """Forward ``/v1/messages`` traffic to ``upstream`` and report each call."""

    def __init__(self, upstream: str, begin: Begin) -> None:
        self.upstream = upstream.rstrip("/")
        self._begin = begin
        self._lock = threading.Lock()
        self._active: dict[int, tuple[Any, Call | None]] = {}
        self._closed = False
        # urllib honors HTTPS_PROXY/NO_PROXY from the environment, as Claude
        # Code itself would for the upstream host.
        self._opener = urllib.request.build_opener()
        handler = type("RelayHandler", (_Handler,), {"relay": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="anvil-model-relay",
                                        daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "ModelRelay":
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop accepting calls and abort every upstream response in flight."""
        with self._lock:
            self._closed = True
            active = list(self._active.values())
            self._active.clear()
        for response, _ in active:
            _abort(response)
        self._server.shutdown()
        self._server.server_close()

    def _track(self, key: int, response: Any, call: Call | None) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._active[key] = (response, call)
            return True

    def _untrack(self, key: int) -> None:
        with self._lock:
            self._active.pop(key, None)


def _abort(response: Any) -> None:
    """Wake a relay thread blocked reading ``response``. Closing the response
    from another thread would wait for that read, so shut its socket down."""
    try:
        response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001 - already closed, or not a socket stream
        pass


class _Handler(BaseHTTPRequestHandler):
    relay: ModelRelay
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _forward(self, method: str) -> None:
        relay = self.relay
        self.close_connection = True
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else None
        call: Call | None = None
        if method == "POST" and self.path.split("?", 1)[0].endswith("/v1/messages"):
            try:
                body = json.loads(raw or b"")
            except ValueError:
                body = None
            if isinstance(body, dict):
                call = relay._begin(body, self.headers.get(AGENT_HEADER))
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
        # The relay must parse the stream, so ask upstream not to compress it.
        headers["Accept-Encoding"] = "identity"
        request = urllib.request.Request(relay.upstream + self.path, data=raw, headers=headers,
                                         method=method)
        try:
            response = relay._opener.open(request, timeout=UPSTREAM_TIMEOUT)
        except urllib.error.HTTPError as error:
            response = error
        except Exception:  # noqa: BLE001 - any upstream failure reaches the client as a 502
            if call is not None:
                call.failed("upstream_unreachable")
            self._reply(502, b'{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}')
            return
        key = id(response)
        if not relay._track(key, response, call):
            response.close()
            if call is not None:
                call.failed("cancelled")
            return
        try:
            self._relay(response, call)
        finally:
            relay._untrack(key)
            response.close()

    def _reply(self, status: int, data: bytes) -> None:
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _relay(self, response: Any, call: Call | None) -> None:
        status = response.status if hasattr(response, "status") else response.code
        try:
            self.send_response(status)
            for name, value in response.headers.items():
                if name.lower() not in _HOP:
                    self.send_header(name, value)
            self.send_header("connection", "close")
            self.end_headers()
            streaming = "text/event-stream" in (response.headers.get("content-type") or "")
            if status >= 400 or not streaming:
                data = response.read()
                if call is not None:
                    # Report before the client can act on the response.
                    if status >= 400:
                        call.failed(f"http_{status}")
                    else:
                        try:
                            message = json.loads(data)
                        except ValueError:
                            call.failed("unparsed_response")
                        else:
                            call.completed(message)
                self.wfile.write(data)
                self.wfile.flush()
                return
            self._stream(response, call)
        except (BrokenPipeError, ConnectionResetError):
            if call is not None:
                call.failed("cancelled")
        except Exception:  # noqa: BLE001 - an upstream read aborted by close, or bad upstream data
            if call is not None:
                call.failed("cancelled" if self.relay._closed else "relay_error")
            if not self.relay._closed:
                raise

    def _stream(self, response: Any, call: Call | None) -> None:
        assembler, lines = _Assembler(), []
        while True:
            line = response.readline()
            if not line:
                break
            self.wfile.write(line)
            if line.strip():
                lines.append(line.decode("utf-8"))
                continue
            self.wfile.flush()
            data = "".join(l[5:].lstrip(" ").rstrip("\r\n") for l in lines if l.startswith("data:"))
            lines = []
            if not data or call is None:
                continue
            try:
                event = json.loads(data)
                assembler.feed(event)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                # Keep forwarding what the capture cannot parse; the call fails.
                call.failed("unparsed_stream")
                call = None
                continue
            call.chunk(event)
        self.wfile.flush()
        if call is None:
            return
        if assembler.done and not assembler.error and assembler.message is not None:
            call.completed(assembler.message)
        else:
            call.failed("stream_error" if assembler.error else "stream_truncated")

    def do_POST(self) -> None:
        self._forward("POST")

    def do_GET(self) -> None:
        self._forward("GET")
