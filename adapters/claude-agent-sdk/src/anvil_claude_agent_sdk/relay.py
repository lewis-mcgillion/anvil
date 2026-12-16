"""A passive model-endpoint relay on 127.0.0.1 (stdlib only).

Claude Code reads ``ANTHROPIC_BASE_URL``. Pointing it here lets the adapter
observe each complete Messages request and its streamed response, which no
hook or transcript exposes (docs/claude-agent-sdk.md). The relay forwards the
request and response bodies unchanged; it only reads them.

Request headers (credentials included) are forwarded upstream and never
handed to the observer. The observer receives parsed bodies, stream events and
the assembled message, and must redact them before retaining anything. An
observer that raises is dropped for that call; the call itself is forwarded
unchanged.

The relay listens on 127.0.0.1 only, and its URL carries a random path token:
a request without it is refused, so another local user cannot inject calls
into the capture.
"""

from __future__ import annotations

import hmac
import http.client
import json
import secrets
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
        self.token = secrets.token_urlsafe(24)
        self._lock = threading.Lock()
        # The upstream socket of each relay thread, so close() can abort it
        # whether the thread waits for response headers or reads the body.
        self._sockets: dict[int, socket.socket] = {}
        self._closed = False
        # urllib honors HTTPS_PROXY/NO_PROXY from the environment, as Claude
        # Code itself would for the upstream host.
        self._opener = urllib.request.build_opener(_TrackedHTTP(self), _TrackedHTTPS(self))
        handler = type("RelayHandler", (_Handler,), {"relay": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="anvil-model-relay",
                                        daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/{self.token}"

    def start(self) -> "ModelRelay":
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop accepting calls and abort every upstream call in flight, also
        one still waiting for response headers. A connection that completes
        after this is closed before any request is sent on it."""
        with self._lock:
            self._closed = True
            active = list(self._sockets.values())
            self._sockets.clear()
        for sock in active:
            _abort(sock)
        self._server.shutdown()
        self._server.server_close()

    def _connected(self, sock: socket.socket) -> None:
        """Called on the relay thread once its upstream connection is open."""
        with self._lock:
            if not self._closed:
                self._sockets[threading.get_ident()] = sock
                return
        sock.close()
        raise ConnectionAbortedError("the model relay is closed")

    def _release(self) -> None:
        with self._lock:
            self._sockets.pop(threading.get_ident(), None)


def _abort(sock: socket.socket) -> None:
    """Wake a relay thread blocked on ``sock``. Closing its response from
    another thread would wait for that read, so shut the socket down (below
    any TLS layer, which must not be torn down from another thread)."""
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001 - already closed
        pass


def _tracked(base: type[http.client.HTTPConnection], relay: ModelRelay) -> type:
    class Tracked(base):  # type: ignore[valid-type, misc]
        def connect(self) -> None:
            super().connect()
            relay._connected(self.sock)
    return Tracked


class _TrackedHTTP(urllib.request.HTTPHandler):
    def __init__(self, relay: ModelRelay) -> None:
        super().__init__()
        self._connection = _tracked(http.client.HTTPConnection, relay)

    def http_open(self, req):
        return self.do_open(self._connection, req)


class _TrackedHTTPS(urllib.request.HTTPSHandler):
    def __init__(self, relay: ModelRelay) -> None:
        super().__init__()
        self._connection = _tracked(http.client.HTTPSConnection, relay)

    def https_open(self, req):
        return self.do_open(self._connection, req, context=self._context)


def _notify(call: Call | None, method: str, *args: Any) -> Call | None:
    """Report to the observer. One that raises is dropped for the rest of the
    call; the forwarded bytes never depend on it."""
    if call is None:
        return None
    try:
        getattr(call, method)(*args)
    except Exception:  # noqa: BLE001 - observer failures never reach the client
        return None
    return call


class _Handler(BaseHTTPRequestHandler):
    relay: ModelRelay
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _target(self) -> str | None:
        """The upstream path, or None when the request lacks the relay token."""
        path, mark, query = self.path.partition("?")
        token, _, rest = path.removeprefix("/").partition("/")
        if not path.startswith("/") or not hmac.compare_digest(token.encode(), self.relay.token.encode()):
            return None
        return "/" + rest + mark + query

    def _body(self) -> bytes | None:
        """The request body, from Content-Length or chunked transfer coding."""
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline(65537).split(b";", 1)[0].strip(), 16)
                if size < 0:
                    raise ValueError("negative chunk size")
                if size == 0:
                    break
                parts.append(self.rfile.read(size))
                self.rfile.readline(65537)
            while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                pass  # trailer fields
            return b"".join(parts)
        length = int(self.headers.get("content-length") or 0)
        return self.rfile.read(length) if length else None

    def _forward(self, method: str) -> None:
        relay = self.relay
        self.close_connection = True
        path = self._target()
        if path is None:
            self._reply(404, b'{"type":"error","error":{"type":"not_found_error","message":"not found"}}')
            return
        try:
            raw = self._body()
        except ValueError:
            self._reply(400, b'{"type":"error","error":{"type":"invalid_request_error","message":"bad body"}}')
            return
        call: Call | None = None
        if method == "POST" and path.split("?", 1)[0].endswith("/v1/messages"):
            try:
                body = json.loads(raw or b"")
            except Exception:  # noqa: BLE001 - not JSON, or too deep to parse
                body = None
            if isinstance(body, dict):
                try:
                    call = relay._begin(body, self.headers.get(AGENT_HEADER))
                except Exception:  # noqa: BLE001 - observer failures never reach the client
                    call = None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
        # The relay must parse the stream, so ask upstream not to compress it.
        headers["Accept-Encoding"] = "identity"
        request = urllib.request.Request(relay.upstream + path, data=raw, headers=headers,
                                         method=method)
        try:
            try:
                response = relay._opener.open(request, timeout=UPSTREAM_TIMEOUT)
            except urllib.error.HTTPError as error:
                response = error
            except Exception:  # noqa: BLE001 - any upstream failure reaches the client as a 502
                _notify(call, "failed", "cancelled" if relay._closed else "upstream_unreachable")
                self._reply(502, b'{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}')
                return
            try:
                if relay._closed:
                    _notify(call, "failed", "cancelled")
                    return
                self._relay(response, call)
            finally:
                response.close()
        finally:
            relay._release()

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
                        _notify(call, "failed", f"http_{status}")
                    else:
                        try:
                            message = json.loads(data)
                        except Exception:  # noqa: BLE001 - not JSON, or too deep to parse
                            _notify(call, "failed", "unparsed_response")
                        else:
                            if isinstance(message, dict):
                                _notify(call, "completed", message)
                            else:
                                _notify(call, "failed", "unparsed_response")
                self.wfile.write(data)
                self.wfile.flush()
                return
            self._stream(response, call)
        except (BrokenPipeError, ConnectionResetError):
            _notify(call, "failed", "cancelled")
        except Exception:  # noqa: BLE001 - an upstream read aborted by close, or bad upstream data
            _notify(call, "failed", "cancelled" if self.relay._closed else "relay_error")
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
            except Exception:  # noqa: BLE001 - keep forwarding what the capture cannot parse
                _notify(call, "failed", "unparsed_stream")
                call = None
                continue
            call = _notify(call, "chunk", event)
        self.wfile.flush()
        if call is None:
            return
        if assembler.done and not assembler.error and assembler.message is not None:
            _notify(call, "completed", assembler.message)
        else:
            _notify(call, "failed", "stream_error" if assembler.error else "stream_truncated")

    def do_POST(self) -> None:
        self._forward("POST")

    def do_GET(self) -> None:
        self._forward("GET")
