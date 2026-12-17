"""A passive model-endpoint relay on 127.0.0.1 (stdlib only).

Claude Code reads ``ANTHROPIC_BASE_URL``. Pointing it here lets the adapter
observe each complete Messages request and its streamed response, which no
hook or transcript exposes (docs/claude-agent-sdk.md). The relay forwards the
request and response bodies unchanged; it only reads them.

Forwarding and observing are kept apart. The handler moves the bytes; every
step that reads them for the capture (decoding, parsing, assembling, calling
the observer) runs in ``_Observer``, under a guard that reports a failure to
the relay's ``report`` callback, ends the call with ``failed`` and stops
observing it. Nothing the capture does changes what is forwarded.

Request headers (credentials included) are forwarded upstream and never
handed to the observer. The observer receives parsed bodies, stream events and
the assembled message, and must redact them before retaining anything.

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
# Told of each capture-side failure: the stage and the exception.
Report = Callable[[str, Exception], None]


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

    def __init__(self, upstream: str, begin: Begin, report: Report | None = None) -> None:
        self.upstream = upstream.rstrip("/")
        self._begin = begin
        self._report = report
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


class _Observer:
    """The capture side of one forwarded call.

    Every method is safe to call from the forwarding path: a failure in
    decoding, parsing or the observer is reported, ends the call with
    ``failed`` once and stops observing it. With no call, nothing is read.
    """

    def __init__(self, relay: ModelRelay) -> None:
        self._relay = relay
        self.call: Call | None = None
        self._assembler = _Assembler()
        self._lines: list[str] = []

    # -- guards --------------------------------------------------------------

    def _report(self, stage: str, exc: Exception) -> None:
        report = self._relay._report
        if report is not None:
            try:
                report(stage, exc)
            except Exception:  # noqa: BLE001 - reporting never reaches forwarding
                pass

    def _drop(self, stage: str, code: str, exc: Exception) -> None:
        """Report ``exc`` and end the call with ``code``."""
        call, self.call = self.call, None
        self._report(stage, exc)
        if call is not None:
            try:
                call.failed(code)
            except Exception:  # noqa: BLE001 - the observer already failed once
                pass

    def _guarded(self, stage: str, code: str, function: Callable[..., None], *args: Any) -> None:
        try:
            function(*args)
        except Exception as exc:  # noqa: BLE001 - capture failures never reach forwarding
            self._drop(stage, code, exc)

    def _notify(self, method: str, *args: Any) -> None:
        """Report to the observer; a terminal report ends the call."""
        call = self.call
        if call is None:
            return
        if method != "chunk":
            self.call = None
        try:
            getattr(call, method)(*args)
        except Exception as exc:  # noqa: BLE001 - observer failures never reach forwarding
            self.call = call
            self._drop("model.observer", "capture_error", exc)

    # -- reports from the forwarding path -------------------------------------

    def begin(self, raw: bytes | None, agent_id: str | None) -> None:
        self._guarded("model.request", "capture_error", self._begin, raw, agent_id)

    def _begin(self, raw: bytes | None, agent_id: str | None) -> None:
        body = json.loads(raw or b"")
        if not isinstance(body, dict):
            raise ValueError("the Messages request is not a JSON object")
        self.call = self._relay._begin(body, agent_id)

    def failed(self, code: str) -> None:
        self._notify("failed", code)

    def response(self, status: int, data: bytes) -> None:
        """A whole (non-streamed or error) response."""
        if self.call is None:
            return
        if status >= 400:
            self._notify("failed", f"http_{status}")
        else:
            self._guarded("model.response", "unparsed_response", self._response, data)

    def _response(self, data: bytes) -> None:
        message = json.loads(data)
        if not isinstance(message, dict):
            raise ValueError("the Messages response is not a JSON object")
        self._notify("completed", message)

    def line(self, line: bytes) -> None:
        """One forwarded line of an event stream."""
        if self.call is not None:
            self._guarded("model.stream", "unparsed_stream", self._line, line)

    def _line(self, line: bytes) -> None:
        if line.strip():
            self._lines.append(line.decode("utf-8"))
            return
        data = "".join(l[5:].lstrip(" ").rstrip("\r\n") for l in self._lines if l.startswith("data:"))
        self._lines = []
        if data:
            event = json.loads(data)
            self._assembler.feed(event)
            self._notify("chunk", event)

    def stream_end(self) -> None:
        if self.call is not None:
            self._guarded("model.stream", "unparsed_stream", self._stream_end)

    def _stream_end(self) -> None:
        assembler = self._assembler
        if assembler.done and not assembler.error and assembler.message is not None:
            self._notify("completed", assembler.message)
        else:
            self._notify("failed", "stream_error" if assembler.error else "stream_truncated")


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
        observer = _Observer(relay)
        if method == "POST" and path.split("?", 1)[0].endswith("/v1/messages"):
            observer.begin(raw, self.headers.get(AGENT_HEADER))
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
                observer.failed("cancelled" if relay._closed else "upstream_unreachable")
                self._reply(502, b'{"type":"error","error":{"type":"api_error","message":"upstream unreachable"}}')
                return
            try:
                if relay._closed:
                    observer.failed("cancelled")
                    return
                self._relay(response, observer)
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

    def _relay(self, response: Any, observer: _Observer) -> None:
        """Forward the response. Only upstream reads and client writes can
        raise here; the observer never does."""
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
                # Report before the client can act on the response.
                observer.response(status, data)
                self.wfile.write(data)
                self.wfile.flush()
                return
            while line := response.readline():
                self.wfile.write(line)
                if not line.strip():
                    self.wfile.flush()
                observer.line(line)
            self.wfile.flush()
            observer.stream_end()
        except (BrokenPipeError, ConnectionResetError):
            observer.failed("cancelled")
        except Exception:  # noqa: BLE001 - an upstream read aborted by close, or a broken upstream
            # Headers are sent: the client sees the connection close, as it
            # would see the upstream's.
            observer.failed("cancelled" if self.relay._closed else "relay_error")

    def do_POST(self) -> None:
        self._forward("POST")

    def do_GET(self) -> None:
        self._forward("GET")
