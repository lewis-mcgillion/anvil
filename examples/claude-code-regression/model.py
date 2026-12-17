"""A scripted stand-in for the Anthropic Messages API, so the tutorial needs no provider key.

It is not a model. It plays one of two fixed scripts, chosen by one rule:
when the description of the plugin's ``stock-notes`` skill says to look up the
SKU first (:data:`LOOKUP_RULE`), it calls the inventory lookup tool before
touching any file; otherwise it skips the lookup. A real model reads the whole
description as instructions; this rule only lets a fix to the plugin change
what the stand-in does.

``python model.py start`` serves it on 127.0.0.1 in the background and writes
its URL to ``.standin/url``, which ``./claude-standin`` passes to Claude Code as
``ANTHROPIC_BASE_URL``. ``python model.py stop`` stops it. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / ".standin"
SKILL = "stock-notes:stock-notes"
#: The words in the skill's description that make the stand-in look up stock first.
LOOKUP_RULE = "look up the sku"
FINAL_TEXT = "Updated notes.txt and wrote summary.txt."
_CWD = re.compile(r"Primary working directory: (\S+)")
_LISTED = re.compile(r"^- " + re.escape(SKILL) + r": (.*)$", re.M)


def looks_up_first(description: str) -> bool:
    return LOOKUP_RULE in description.lower()


def plan(cwd: str, description: str) -> list[tuple[str, dict]]:
    """The tool calls the stand-in makes in ``cwd`` for a skill with ``description``."""
    notes, summary = f"{cwd}/notes.txt", f"{cwd}/summary.txt"
    calls = [
        ("Read", {"file_path": notes}),
        ("Edit", {"file_path": notes, "old_string": "hello", "new_string": "hello world"}),
        ("Write", {"file_path": summary, "content": "SKU A is available\n"}),
    ]
    if looks_up_first(description):
        calls.insert(0, ("mcp__inventory__lookup", {"sku": "A"}))
    return calls


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def reply(body: dict) -> list[dict]:
    """The content of the stand-in's next assistant message."""
    if not body.get("tools"):
        return [{"type": "text", "text": "ok"}]
    text = "\n".join(_strings(body.get("system")) + _strings(body.get("messages")))
    cwd = _CWD.search(text)
    listed = _LISTED.search(text)
    calls = plan(cwd.group(1) if cwd else "/nonexistent", listed.group(1) if listed else "")
    done = sum(1 for message in body.get("messages", []) if isinstance(message.get("content"), list)
               for block in message["content"] if block.get("type") == "tool_result")
    if done >= len(calls):
        return [{"type": "text", "text": FINAL_TEXT}]
    name, arguments = calls[done]
    return [{"type": "tool_use", "id": f"toolu_standin_{done + 1}", "name": name, "input": arguments}]


def _events(message: dict) -> list[dict]:
    """``message`` as Messages API stream events."""
    events = [{"type": "message_start", "message": dict(message, content=[], stop_reason=None)}]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            start, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events += [{"type": "content_block_start", "index": index, "content_block": start},
                   {"type": "content_block_delta", "index": index, "delta": delta},
                   {"type": "content_block_stop", "index": index}]
    return events + [{"type": "message_delta", "usage": {"output_tokens": 1},
                      "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None}},
                     {"type": "message_stop"}]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": "stand-in"}})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        path = self.path.split("?", 1)[0]
        if path.endswith("/count_tokens"):
            self._json(200, {"input_tokens": 1})
            return
        if not path.endswith("/v1/messages"):
            self.do_GET()
            return
        content = reply(body)
        message = {"id": "msg_standin", "type": "message", "role": "assistant",
                   "model": body.get("model", "stand-in"), "content": content,
                   "stop_reason": "tool_use" if content[-1]["type"] == "tool_use" else "end_turn",
                   "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        if not body.get("stream"):
            self._json(200, message)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in _events(message):
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        self.close_connection = True


def start() -> None:
    """Serve in a background process; write ``.standin/url`` and ``.standin/pid``."""
    stop()
    for directory in ("home", "config"):
        (STATE / directory).mkdir(parents=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    url = "http://127.0.0.1:%d" % server.server_address[1]
    pid = os.fork()
    if pid == 0:
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        server.serve_forever()
        os._exit(0)
    server.server_close()
    (STATE / "pid").write_text(f"{pid}\n")
    (STATE / "url").write_text(url + "\n")
    print(f"stand-in model listening on {url}")


def stop() -> None:
    """Stop a started stand-in and remove ``.standin``."""
    pid_file = STATE / "pid"
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass
    shutil.rmtree(STATE, ignore_errors=True)


if __name__ == "__main__":
    commands = {"start": start, "stop": stop}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit("usage: python model.py start|stop")
    commands[sys.argv[1]]()
