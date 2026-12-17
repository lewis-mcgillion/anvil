"""Stdio transport for a generated MCP fixture server (``anvil_server.replay.mcp``).

Claude Code starts this as the replacement for a production MCP server, with
the command ``anvil_server.mcp_fixtures`` writes into the configuration. It
needs only the standard library and this package's stdlib-only replay
modules, reads newline-delimited JSON-RPC from stdin, writes replies to
stdout, and writes evidence (what was served and refused, never payloads)
after every tool call and when its input ends or it receives SIGTERM.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from .canonical import CanonicalizationError
from .replay.fixtures import ReplayError
from .replay.mcp import McpFixtureServer, jsonrpc_error

MAX_LINE = 9 * 1024 * 1024
MAX_PLAN_BYTES = 80 * 1024 * 1024


def _write_evidence(path: Path | None, evidence: dict) -> None:
    if path is None:
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".evidence-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(evidence, handle, sort_keys=True)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def load_plan(path: Path) -> dict:
    data = Path(path).read_bytes()
    if len(data) > MAX_PLAN_BYTES:
        raise ReplayError("RESOURCE_LIMIT", "Plan exceeds byte limit")
    try:
        return json.loads(data)
    except (ValueError, RecursionError) as error:
        raise ReplayError("INVALID_PLAN", "Plan is not valid JSON") from error


def serve(plan_path: Path, *, manifest_sha256: str, evidence_path: Path | None,
          stdin: TextIO, stdout: TextIO) -> int:
    """Serve newline-delimited JSON-RPC until end of input; evidence after every call and at exit."""
    server = McpFixtureServer(load_plan(Path(plan_path)), expected_manifest_sha256=manifest_sha256)
    evidence_path = Path(evidence_path) if evidence_path is not None else None
    _write_evidence(evidence_path, server.evidence())

    def send(reply: dict) -> None:
        stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        stdout.flush()

    try:
        while True:
            line = stdin.readline(MAX_LINE + 1)
            if not line:
                break
            if len(line) > MAX_LINE and not line.endswith("\n"):
                # The rest of the line cannot be framed: refuse and stop reading.
                server.abort("unmatched", "REQUEST_TOO_LARGE")
                send(jsonrpc_error(None, -32600, "Request exceeds the fixture server's size limit"))
                break
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                send(jsonrpc_error(None, -32700, "Parse error"))
                continue
            reply = server.handle(message)
            if reply is not None:
                send(reply)
            if type(message) is dict and message.get("method") == "tools/call":
                _write_evidence(evidence_path, server.evidence())
    finally:
        _write_evidence(evidence_path, server.close())
    return 0


def _terminate(signum, frame) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="anvil-mcp-fixture-server")
    parser.add_argument("plan", type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--evidence", type=Path)
    arguments = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        return serve(arguments.plan, manifest_sha256=arguments.manifest_sha256,
                     evidence_path=arguments.evidence, stdin=sys.stdin, stdout=sys.stdout)
    except (ReplayError, CanonicalizationError, OSError) as error:
        code = getattr(error, "code", type(error).__name__)
        sys.stderr.write(f"anvil MCP fixture server stopped: {code}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
